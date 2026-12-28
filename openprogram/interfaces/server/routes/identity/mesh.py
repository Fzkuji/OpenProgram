"""Symmetric N-computer mesh federation, unified catalog, CRDT state & any-node messaging HTTP/SSE routes."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from openprogram.operations.mesh.coordinator import (
    MESH_PATH_HEADER,
    MeshCoordinator,
    MeshCoordinatorError,
    build_mesh_pairing_link,
    get_mesh_coordinator,
)
from openprogram.state.mesh_state import (
    DEFAULT_DELTA_PAGE_MAX_BYTES,
    OWNER_AUTHORITY_PERMISSION,
    MeshPeer,
    parse_delta_cursor,
)

_MAX_MESH_BODY_BYTES = 1_048_576  # 1 MiB
_SSE_EVENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_log = logging.getLogger(__name__)


class _BadMeshInput(ValueError):
    """Raised when numeric or structural request parameters are invalid."""


def _parse_int(val: Any, default: int = 0, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if val is None or val == "":
        num = default
    elif isinstance(val, bool):
        raise _BadMeshInput("boolean is not allowed where integer is expected")
    elif isinstance(val, int):
        num = val
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise _BadMeshInput("non-finite number")
        num = int(val)
    elif isinstance(val, str):
        try:
            num = int(val.strip())
        except ValueError as exc:
            raise _BadMeshInput(f"invalid integer: {val!r}") from exc
    else:
        raise _BadMeshInput(f"invalid integer type: {type(val).__name__}")
    if minimum is not None and num < minimum:
        raise _BadMeshInput(f"value {num} must be >= {minimum}")
    if maximum is not None and num > maximum:
        raise _BadMeshInput(f"value {num} must be <= {maximum}")
    return num


def _parse_finite_float(
    val: Any,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if val is None or val == "":
        num = default
    elif isinstance(val, bool):
        raise _BadMeshInput("boolean is not allowed where float is expected")
    else:
        try:
            num = float(val)
        except (TypeError, ValueError) as exc:
            raise _BadMeshInput(f"invalid float: {val!r}") from exc
    if not math.isfinite(num):
        raise _BadMeshInput("non-finite float")
    if minimum is not None and num < minimum:
        return minimum
    if maximum is not None and num > maximum:
        return maximum
    return num


def _safe_sse_event(raw: Any) -> str:
    s = str(raw or "mesh.event").replace("\r", "").replace("\n", "").strip()
    if _SSE_EVENT_RE.fullmatch(s):
        return s
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", s)[:64]
    return cleaned or "mesh.event"


def _authorize_base(request: Request, *, required_scope: str) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    from openprogram.interfaces.server.rbac import authorize_route_actor

    actor, _ctx, err = authorize_route_actor(request, required_scope)
    if err == 403:
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    if err == 401 or actor is None:
        return None, JSONResponse({"error": "unauthorized"}, status_code=401)
    return actor, None


def _require_operator(
    request: Request,
    *,
    required_scope: str = "mesh:admin",
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    actor, err = _authorize_base(request, required_scope=required_scope)
    if err is not None or actor is None:
        return None, err
    if actor.get("speaker_kind") == "mesh_peer":
        return None, JSONResponse({"error": "operator_privilege_required"}, status_code=403)
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope

    if actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS and "*" not in (actor.get("scopes") or ()):
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    if actor.get("role") == "owner" or authority_has_scope(actor, required_scope):
        return actor, None
    return None, JSONResponse({"error": "forbidden"}, status_code=403)


async def _require_peer_or_operator(
    request: Request,
    coord: MeshCoordinator,
    *,
    peer_permission: str | None = None,
    operator_scope: str = "mesh:read",
) -> tuple[dict[str, Any] | None, MeshPeer | None, JSONResponse | None]:
    actor, err = _authorize_base(request, required_scope="mesh:peer")
    if err is not None:
        # Caller might be an operator with mesh:read / mesh:write / mesh:* instead of mesh:peer
        actor_op, err_op = _authorize_base(request, required_scope=operator_scope)
        if err_op is not None or actor_op is None:
            return None, None, err_op or err
        if actor_op.get("speaker_kind") == "mesh_peer":
            return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
        return actor_op, None, None

    assert actor is not None
    if actor.get("speaker_kind") == "mesh_peer":
        peer_nid = str(actor.get("peer_node_id") or "").strip()
        if not peer_nid:
            return None, None, JSONResponse({"error": "unknown_peer"}, status_code=403)
        st = coord.store()
        if await asyncio.to_thread(st.is_revoked, peer_nid):
            return None, None, JSONResponse({"error": "peer_revoked"}, status_code=403)
        peer = await asyncio.to_thread(st.get_peer, peer_nid)
        if peer is None or peer.status == "revoked":
            return None, None, JSONResponse({"error": "unknown_peer"}, status_code=403)
        if peer_permission is not None and peer_permission not in peer.permissions:
            return None, None, JSONResponse({"error": f"peer lacks {peer_permission} permission"}, status_code=403)
        # For the rest of this request: a turn it starts runs with the owner's
        # authority only when the paired computer holds it.
        from openprogram.runtime.permissions.authority import serve_mesh_peer

        serve_mesh_peer(
            peer.node_id,
            peer.display_name,
            as_owner=OWNER_AUTHORITY_PERMISSION in peer.permissions,
        )
        return actor, peer, None

    from openprogram.state.authority import authority_has_scope

    if actor.get("role") == "owner" or authority_has_scope(actor, operator_scope):
        return actor, None, None
    return None, None, JSONResponse({"error": "forbidden"}, status_code=403)


async def _require_peer_or_owner(
    request: Request,
    coord: MeshCoordinator,
    *,
    peer_permission: str | None = None,
    operator_scope: str = "mesh:read",
) -> tuple[dict[str, Any] | None, MeshPeer | None, JSONResponse | None]:
    """As ``_require_peer_or_operator``, for what conversations of any computer hold.

    Another computer's conversation belongs to no workspace known here, and the
    peer takes what this node sends as this node's. An API key or another scoped
    identity is therefore refused, whatever its scopes, before anything is read
    or sent.
    """
    actor, peer, err = await _require_peer_or_operator(
        request, coord, peer_permission=peer_permission, operator_scope=operator_scope)
    if err is None and peer is None:
        from openprogram.interfaces.server.rbac import limited_access

        if limited_access(request.scope):
            return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
    return actor, peer, err


async def _read_json_obj(
    request: Request,
    *,
    max_bytes: int = _MAX_MESH_BODY_BYTES,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > max_bytes:
                return None, JSONResponse({"error": "payload_too_large"}, status_code=413)
        except ValueError:
            pass
    raw = await request.body()
    if len(raw) > max_bytes:
        return None, JSONResponse({"error": "payload_too_large"}, status_code=413)
    try:
        parsed = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(parsed, dict):
        return None, JSONResponse({"error": "JSON payload must be an object"}, status_code=400)
    return parsed, None


def register(app: FastAPI, *, coordinator: MeshCoordinator | None = None) -> None:
    """Mount symmetric multi-computer mesh endpoints onto *app*."""
    router = APIRouter(tags=["mesh"])

    def _coord() -> MeshCoordinator:
        if coordinator is not None:
            return coordinator
        attached = getattr(app.state, "mesh_coordinator", None)
        return attached if isinstance(attached, MeshCoordinator) else get_mesh_coordinator()

    @router.post("/api/mesh/pair/mutual")
    async def post_mesh_pair_mutual(request: Request):
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        coord = _coord()
        res, status, err_msg = await asyncio.to_thread(coord.accept_mutual_pairing, body)
        if status != 200 or res is None:
            return JSONResponse({"error": err_msg or "pairing_failed"}, status_code=status)
        return JSONResponse(res, status_code=200)

    @router.get("/api/mesh/status")
    async def get_mesh_status(request: Request):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:read")
        if err is not None:
            return err
        st = coord.store()
        ident, peers, outbox = await asyncio.gather(
            asyncio.to_thread(st.get_identity),
            asyncio.to_thread(st.list_peers),
            asyncio.to_thread(st.list_outbox, status="queued"),
        )
        return JSONResponse({
            "identity": ident.to_dict(),
            "peers": [p.to_public_dict() for p in peers],
            "online_peers": sum(1 for p in peers if p.status == "online"),
            "total_peers": len(peers),
            "queued_outbox": len(outbox),
            "routes": coord.local_routes(),
        })

    @router.post("/api/mesh/pairings")
    async def post_create_mesh_pairing(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        try:
            ttl_s = _parse_finite_float(body.get("ttl_s"), 600.0, minimum=30.0, maximum=3600.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        coord = _coord()
        st = coord.store()
        code, expires_at = await asyncio.to_thread(
            st.create_pairing_code,
            label=str(body["label"]) if body.get("label") else None,
            permissions=body.get("permissions"),
            auto_mesh=bool(body.get("auto_mesh", True)),
            ttl_s=ttl_s,
        )
        ident = await asyncio.to_thread(st.get_identity)
        routes = coord.local_routes()
        if not routes:
            scheme = (request.url.scheme or "http").lower()
            host = str(request.headers.get("host") or request.url.netloc or "127.0.0.1:18100").strip()
            routes = [f"{scheme}://{host}"]
        return JSONResponse({
            "code": code,
            "expires_at": expires_at,
            "mesh_id": ident.mesh_id,
            "node_id": ident.node_id,
            "link": build_mesh_pairing_link(routes, code),
            "routes": routes,
        })

    @router.post("/api/mesh/join")
    async def post_mesh_join(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        target = str(body.get("link") or body.get("remote_url") or body.get("url") or "").strip()
        code = str(body["code"]).strip() if body.get("code") else None
        local_routes = body.get("local_routes") if isinstance(body.get("local_routes"), list) else None
        try:
            res = await _coord().join_remote(target, code, local_routes=local_routes)
            return JSONResponse(res)
        except MeshCoordinatorError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/mesh/peers")
    async def get_mesh_peers(request: Request):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:read")
        if err is not None:
            return err
        peers = await asyncio.to_thread(coord.store().list_peers)
        return JSONResponse({"peers": [p.to_public_dict() for p in peers]})

    @router.delete("/api/mesh/peers/{node_id}")
    async def delete_mesh_peer(node_id: str, request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        reason = str(request.query_params.get("reason") or "revoked by operator")
        res = await _coord().revoke_node(node_id, reason=reason)
        return JSONResponse(res)

    @router.patch("/api/mesh/peers/{node_id}/permissions")
    async def patch_mesh_peer_permissions(node_id: str, request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        perms = body.get("permissions")
        if not isinstance(perms, list):
            return JSONResponse({"error": "permissions must be a list"}, status_code=400)
        peer = await asyncio.to_thread(_coord().store().update_peer_permissions, node_id, perms)
        if peer is None:
            return JSONResponse({"error": "peer_not_found"}, status_code=404)
        return JSONResponse({"peer": peer.to_public_dict()})

    @router.post("/api/mesh/peers/introduce")
    async def post_mesh_introduce(request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="transitive_introduce",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        if peer is None:
            return JSONResponse({"error": "peer_credential_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        res, status, err_msg = await coord.handle_peer_introduction(introducer_peer=peer, payload=body)
        if status != 200 or res is None:
            return JSONResponse({"error": err_msg or "introduction_failed"}, status_code=status)
        return JSONResponse(res)

    @router.post("/api/mesh/sync/delta")
    async def post_mesh_sync_delta(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:admin")
        if err is not None:
            return err
        assert actor is not None
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        try:
            since_clk = _parse_int(body.get("peer_known_clock"), 0, minimum=0)
            remote_clk = _parse_int(body.get("lamport_clock"), 0, minimum=0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        st = coord.store()
        src = peer.node_id if peer is not None else str(body.get("source_node_id") or "")
        allow_projs = True if peer is None else ("read_projects" in peer.permissions)
        allow_crdt = True if peer is None else ("sync_memory" in peer.permissions)
        allow_msgs = True if peer is None else ("send_messages" in peer.permissions)
        allow_revs = True if peer is None else ("revoke_peers" in peer.permissions)
        ss = coord.get_session_store()
        if ss is not None and allow_projs:
            from openprogram.operations.mesh.session_sync import export_local_sessions_to_mesh

            await asyncio.to_thread(export_local_sessions_to_mesh, mesh_store=st, session_store=ss)
        applied = await asyncio.to_thread(
            st.apply_delta_snapshot,
            src,
            body,
            source_peer_node_id=peer.node_id if peer is not None else None,
            allow_crdt=allow_crdt,
            allow_messages=allow_msgs,
            allow_revocations=allow_revs,
        )
        if ss is not None and (
            int(applied.get("messages") or 0) > 0 or int(applied.get("sessions") or 0) > 0
        ):
            from openprogram.operations.mesh.session_sync import hydrate_mesh_sessions_into_store

            await asyncio.to_thread(hydrate_mesh_sessions_into_store, mesh_store=st, session_store=ss)
        if int(applied.get("crdt") or 0) > 0:
            from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
            from openprogram.operations.mesh.telemetry import sync_telemetry_from_crdt

            await asyncio.to_thread(sync_telemetry_from_crdt, st)
            await asyncio.to_thread(get_mesh_continuity_hub().sync_from_crdt, st)
        for rev_nid in applied.get("revoked_node_ids") or ():
            await coord.apply_local_peer_teardown(str(rev_nid))
        raw_vec = body.get("peer_version_vector")
        req_vec: dict[str, int] | None = None
        if isinstance(raw_vec, dict):
            req_vec = {
                str(k): int(v)
                for k, v in raw_vec.items()
                if str(k or "").strip() and isinstance(v, int) and not isinstance(v, bool) and v >= 0
            }
        if bool(body.get("skip_snapshot")):
            snap = await asyncio.to_thread(
                st.export_delta_ack,
                include_crdt=allow_crdt,
                include_messages=allow_msgs,
            )
        else:
            parsed_cur = parse_delta_cursor(body.get("delta_cursor"))
            snap = await asyncio.to_thread(
                st.export_delta_snapshot,
                since_lamport=since_clk,
                since_vector=req_vec,
                delta_cursor=parsed_cur,
                include_projects=allow_projs,
                include_crdt=allow_crdt,
                include_messages=allow_msgs,
                max_bytes=DEFAULT_DELTA_PAGE_MAX_BYTES,
            )
        if peer is not None:
            applied_vec: dict[str, int] = dict(applied.get("applied_vector") or {})
            if applied_vec:
                await asyncio.to_thread(st.update_peer_version_vector, peer.node_id, applied_vec)
            await asyncio.to_thread(st.set_peer_status, peer.node_id, "online", sync_clock=remote_clk)
        return JSONResponse({"applied": applied, "snapshot": snap})

    @router.post("/api/mesh/sync/anti-entropy")
    async def post_mesh_sync_anti_entropy(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:admin")
        if err is not None:
            return err
        assert actor is not None
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        if peer is None and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS and "*" not in (actor.get("scopes") or ()):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        raw_nb = body.get("num_buckets")
        raw_lim = body.get("limit")
        if isinstance(raw_nb, bool) or isinstance(raw_lim, bool):
            return JSONResponse({"error": "num_buckets and limit must be integers"}, status_code=400)
        try:
            num_buckets = _parse_int(raw_nb, 32, minimum=4, maximum=128)
            limit = _parse_int(raw_lim, 500, minimum=1, maximum=1000)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        allow_crdt = True if peer is None else ("sync_memory" in peer.permissions)
        allow_msgs = True if peer is None else ("send_messages" in peer.permissions)
        local_ae = await asyncio.to_thread(
            st.compute_anti_entropy_buckets,
            num_buckets=num_buckets,
            include_crdt=allow_crdt,
            include_messages=allow_msgs,
        )
        mismatched: list[int] = []
        caller_buckets = body.get("buckets")
        if isinstance(caller_buckets, list):
            for idx, local_h in enumerate(local_ae["buckets"]):
                rem_h = str(caller_buckets[idx]) if idx < len(caller_buckets) else ""
                if rem_h != local_h:
                    mismatched.append(idx)
        explicit_ids = body.get("bucket_ids")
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
        return JSONResponse({
            "lamport_clock": ident.lamport_clock,
            "root_hash": local_ae["root_hash"],
            "num_buckets": local_ae["num_buckets"],
            "buckets": local_ae["buckets"],
            "mismatched_buckets": mismatched,
            "version_vector": await asyncio.to_thread(st.local_version_vector),
            **repair,
        })

    @router.post("/api/mesh/sync/trigger")
    async def post_mesh_sync_trigger(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        peer_id = str(request.query_params.get("node_id") or "").strip()
        if not peer_id:
            with contextlib.suppress(Exception):
                raw_body = await request.body()
                if raw_body:
                    import json as _json

                    doc = _json.loads(raw_body.decode("utf-8"))
                    if isinstance(doc, dict):
                        peer_id = str(doc.get("node_id") or doc.get("peer_id") or "").strip()
        coord = _coord()
        if peer_id:
            try:
                res = await coord.sync_with_peer(peer_id)
                return JSONResponse({"results": {peer_id: res}})
            except MeshCoordinatorError as exc:
                return JSONResponse({"results": {peer_id: {"ok": False, "error": str(exc)}}}, status_code=404)
        res = await coord.sync_all_peers()
        return JSONResponse({"results": res})

    @router.post("/api/mesh/revocations")
    async def post_mesh_revocation(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="revoke_peers",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        assert actor is not None
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        target_nid = str(body.get("node_id") or "").strip()
        if not target_nid:
            return JSONResponse({"error": "node_id is required"}, status_code=400)
        try:
            lamport_ts = _parse_int(body.get("lamport_ts"), 0, minimum=0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        revoker = peer.node_id if peer is not None else str(body.get("revoked_by_node_id") or "operator")
        try:
            changed = await asyncio.to_thread(
                coord.store().apply_revocation,
                target_nid,
                revoked_by_node_id=revoker,
                reason=str(body.get("reason") or ""),
                lamport_ts=lamport_ts,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if changed:
            await coord.apply_local_peer_teardown(target_nid)
        return JSONResponse({"ok": True, "applied": changed})

    @router.get("/api/mesh/projects")
    async def get_mesh_projects(request: Request, include_offline: bool = True):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        items = await asyncio.to_thread(coord.store().list_unified_projects, include_offline=include_offline)
        return JSONResponse({"projects": items})

    @router.post("/api/mesh/projects/publish")
    async def post_publish_mesh_project(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        coord = _coord()
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        payload = body.get("projects") if isinstance(body.get("projects"), list) else [body]
        from openprogram.interfaces.server.remote_machines.mesh_bridge import with_repo_fingerprints
        payload = await asyncio.to_thread(with_repo_fingerprints, payload)
        cnt = await asyncio.to_thread(st.upsert_projects, ident.node_id, payload)
        await coord.broadcast_event_to_peers({"type": "mesh.projects_updated", "node_id": ident.node_id})
        return JSONResponse({"published": cnt})

    @router.get("/api/mesh/sessions")
    async def get_mesh_sessions(
        request: Request,
        mesh_project_id: str | None = None,
        owner_node_id: str | None = None,
        include_offline: bool = True,
    ):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        items = await asyncio.to_thread(
            coord.store().list_unified_sessions,
            mesh_project_id=mesh_project_id,
            owner_node_id=owner_node_id,
            include_offline=include_offline,
        )
        return JSONResponse({"sessions": items})

    @router.post("/api/mesh/sessions/publish")
    async def post_publish_mesh_session(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        coord = _coord()
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        payload = body.get("sessions") if isinstance(body.get("sessions"), list) else [body]
        cnt = await asyncio.to_thread(st.upsert_sessions, ident.node_id, payload)
        await coord.broadcast_event_to_peers({"type": "mesh.sessions_updated", "node_id": ident.node_id})
        return JSONResponse({"published": cnt})

    @router.get("/api/mesh/sessions/{session_id}/messages")
    async def get_mesh_session_messages(session_id: str, request: Request, limit: int = 100):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        msgs = await asyncio.to_thread(coord.store().list_messages, session_id, limit=limit)
        return JSONResponse({"messages": msgs})

    @router.post("/api/mesh/messages")
    async def post_mesh_message(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="send_messages",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        assert actor is not None
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        raw_path = str(request.headers.get(MESH_PATH_HEADER) or "").strip()
        visited = tuple(p.strip() for p in raw_path.split(",") if p.strip())
        ident = await asyncio.to_thread(coord.store().get_identity)
        req_origin = str(body.get("origin_node_id") or "").strip() or None
        if peer is not None:
            if req_origin == ident.node_id:
                return JSONResponse({"error": "origin_node_id spoofing rejected"}, status_code=403)
            if len(visited) <= 1:
                req_origin = peer.node_id
            elif visited[-1] != peer.node_id:
                return JSONResponse({"error": "mesh forwarding path mismatch"}, status_code=403)
        try:
            res = await coord.dispatch_message(
                session_id=str(body.get("session_id") or ""),
                content=str(body.get("content") or ""),
                client_msg_id=str(body["client_msg_id"]) if body.get("client_msg_id") else None,
                mesh_project_id=str(body["mesh_project_id"]) if body.get("mesh_project_id") else None,
                target_node_id=str(body["target_node_id"]) if body.get("target_node_id") else None,
                queue_if_offline=bool(body.get("queue_if_offline", True)),
                visited_path=visited,
                origin_node_id=req_origin,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except MeshCoordinatorError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/mesh/state")
    async def get_mesh_state(request: Request, namespace: str | None = None):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_memory",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        entries = await asyncio.to_thread(coord.store().list_crdt, namespace=namespace)
        return JSONResponse({"entries": [e.to_dict() for e in entries]})

    @router.put("/api/mesh/state/{namespace}/{key}")
    async def put_mesh_state(namespace: str, key: str, request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_memory",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        val = body["value"] if "value" in body else body
        entry = await coord.set_shared_state(
            namespace,
            key,
            val,
            deleted=False,
            origin_node_id=peer.node_id if peer is not None else None,
        )
        return JSONResponse({"entry": entry})

    @router.delete("/api/mesh/state/{namespace}/{key}")
    async def delete_mesh_state(namespace: str, key: str, request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_memory",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        entry = await coord.set_shared_state(
            namespace,
            key,
            None,
            deleted=True,
            origin_node_id=peer.node_id if peer is not None else None,
        )
        return JSONResponse({"entry": entry})

    @router.post("/api/mesh/search")
    async def post_mesh_search(request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        try:
            limit = _parse_int(body.get("limit"), 20, minimum=1, maximum=100)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw_kinds = body.get("kinds")
        kinds = [str(k).strip().lower() for k in raw_kinds] if isinstance(raw_kinds, list) else None
        try:
            res = await asyncio.to_thread(
                coord.unified_search,
                str(body.get("query") or ""),
                limit=limit,
                kinds=kinds,
                for_peer=peer is not None,
                allowed_permissions=peer.permissions if peer is not None else None,
            )
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(res)

    @router.post("/api/mesh/search/federated")
    async def post_mesh_search_federated(request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        try:
            limit = _parse_int(body.get("limit"), 20, minimum=1, maximum=100)
            raw_timeout = float(body.get("timeout_s") if body.get("timeout_s") is not None else 3.0)
        except (TypeError, ValueError, _BadMeshInput) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw_kinds = body.get("kinds")
        kinds = [str(k).strip().lower() for k in raw_kinds] if isinstance(raw_kinds, list) else None
        # Remote peer callers never trigger secondary fan-out (strict 1-hop anti-amplification).
        include_peers = False if peer is not None else bool(body.get("include_peers", True))
        try:
            res = await coord.federated_search(
                str(body.get("query") or ""),
                kinds=kinds,
                limit=limit,
                include_peers=include_peers,
                timeout_s=raw_timeout,
                for_peer=peer is not None,
                allowed_permissions=peer.permissions if peer is not None else None,
            )
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(res)

    @router.post("/api/mesh/events/ingest")
    async def post_mesh_event_ingest(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:admin")
        if err is not None:
            return err
        assert actor is not None
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        ev_type = _safe_sse_event(body.get("type") or "mesh.event")
        sanitized_event = {**body, "type": ev_type}
        if peer is not None:
            sanitized_event["source_node_id"] = peer.node_id

        if ev_type == "mesh.crdt_updated" and isinstance(body.get("entry"), dict):
            if peer is not None and "sync_memory" not in peer.permissions:
                return JSONResponse({"error": "peer lacks sync_memory permission"}, status_code=403)
            ent = body["entry"]
            if ent.get("namespace") and ent.get("key"):
                try:
                    lts = _parse_int(ent.get("lamport_ts"), 0, minimum=0)
                except _BadMeshInput as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                orig = str(ent.get("origin_node_id") or (peer.node_id if peer else "peer")).strip()
                if orig == ident.node_id or await asyncio.to_thread(st.is_revoked, orig):
                    return JSONResponse({"error": "spoofed origin_node_id"}, status_code=403)
                try:
                    await asyncio.to_thread(
                        st.put_crdt,
                        str(ent["namespace"]),
                        str(ent["key"]),
                        ent.get("value"),
                        deleted=bool(ent.get("deleted", False)),
                        lamport_ts=lts,
                        origin_node_id=peer.node_id if peer is not None and orig not in {p.node_id for p in await asyncio.to_thread(st.list_peers)} else orig,
                    )
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
        elif ev_type == "mesh.message_delivered" and isinstance(body.get("message"), dict):
            if peer is not None and "send_messages" not in peer.permissions:
                return JSONResponse({"error": "peer lacks send_messages permission"}, status_code=403)
            msg = body["message"]
            if msg.get("client_msg_id") and msg.get("session_id"):
                try:
                    lts = _parse_int(msg.get("lamport_ts"), 0, minimum=0)
                except _BadMeshInput as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                onid = str(msg.get("owner_node_id") or body.get("owner_node_id") or (peer.node_id if peer else "peer")).strip()
                orig = str(msg.get("origin_node_id") or (peer.node_id if peer else "peer")).strip()
                if onid == ident.node_id or (peer is not None and onid != peer.node_id) or await asyncio.to_thread(st.is_revoked, onid):
                    return JSONResponse({"error": "spoofed owner_node_id"}, status_code=403)
                if orig == ident.node_id:
                    return JSONResponse({"error": "spoofed origin_node_id"}, status_code=403)
                try:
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
                        lamport_ts=lts,
                    )
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
        elif ev_type == "mesh.session_handed_off" and body.get("session_id"):
            sid = str(body.get("session_id") or "").strip()
            from_nid = str(body.get("from_node_id") or "").strip()
            to_nid = str(body.get("to_node_id") or "").strip()
            if (
                sid
                and from_nid
                and to_nid
                and from_nid != ident.node_id
                and to_nid != ident.node_id
                and not await asyncio.to_thread(st.is_revoked, to_nid)
            ):
                if peer is not None and peer.node_id not in {from_nid, to_nid}:
                    return JSONResponse({"error": "spoofed session handoff event"}, status_code=403)
                try:
                    lts = _parse_int(body.get("lamport_ts"), 0, minimum=0)
                    await asyncio.to_thread(
                        st.transfer_session_owner,
                        sid,
                        to_nid,
                        mesh_project_id=str(body["mesh_project_id"]) if body.get("mesh_project_id") else None,
                        lamport_ts=lts if lts > 0 else None,
                        expected_prev_owner_node_id=from_nid,
                    )
                except PermissionError:
                    return JSONResponse({"error": "session ownership mismatch on handoff event"}, status_code=403)
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
        coord.publish_local_event(sanitized_event)
        return JSONResponse({"ok": True})

    @router.get("/api/mesh/events")
    async def get_mesh_events(request: Request, once: bool = False):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_owner(request, coord, operator_scope="mesh:read")
        if err is not None:
            return err

        async def _sse():
            recent = coord.recent_events(limit=25)
            for ev in recent:
                yield f"event: {_safe_sse_event(ev.get('type'))}\ndata: {json.dumps(ev, default=str)}\n\n"
            if once:
                return
            q = coord.subscribe_events()
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"event: {_safe_sse_event(ev.get('type'))}\ndata: {json.dumps(ev, default=str)}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                coord.unsubscribe_events(q)

        return StreamingResponse(_sse(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @router.post("/api/mesh/outbox/flush")
    async def post_mesh_outbox_flush(request: Request, target_node_id: str | None = None):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        flushed = await _coord().flush_outbox(target_node_id=target_node_id)
        return JSONResponse({"flushed": flushed})

    @router.post("/api/mesh/messages/stream")
    async def post_mesh_message_stream(request: Request, mode: str | None = None):
        from openprogram.operations.mesh.coordinator import MeshCoordinatorError
        from openprogram.operations.mesh.turn_stream import get_mesh_turn_stream_broker

        coord = _coord()
        actor, peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="send_messages",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        assert actor is not None
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None

        raw_path = str(request.headers.get(MESH_PATH_HEADER) or "").strip()
        visited = tuple(p.strip() for p in raw_path.split(",") if p.strip())
        ident = await asyncio.to_thread(coord.store().get_identity)
        req_origin = str(body.get("origin_node_id") or "").strip() or None
        if peer is not None:
            if req_origin == ident.node_id:
                return JSONResponse({"error": "origin_node_id spoofing rejected"}, status_code=403)
            if len(visited) <= 1:
                req_origin = peer.node_id
            elif visited[-1] != peer.node_id:
                return JSONResponse({"error": "mesh forwarding path mismatch"}, status_code=403)

        eff_mode = str(mode or body.get("mode") or "sse").strip().lower()
        broker = get_mesh_turn_stream_broker()
        if eff_mode == "json":
            try:
                res = await broker.dispatch_streaming_turn(
                    coord,
                    session_id=str(body.get("session_id") or ""),
                    content=str(body.get("content") or ""),
                    target_node_id=str(body["target_node_id"]) if body.get("target_node_id") else None,
                    project_id=str(body["project_id"]) if body.get("project_id") else None,
                    client_msg_id=str(body["client_msg_id"]) if body.get("client_msg_id") else None,
                    visited_path=visited,
                    origin_node_id=req_origin,
                    force_takeover=bool(body.get("force_takeover", False)),
                )
                return JSONResponse(res)
            except PermissionError as exc:
                return JSONResponse({"error": str(exc)}, status_code=403)
            except (MeshCoordinatorError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)

        frame_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=1024)

        async def _on_frame(frame: dict[str, Any]) -> None:
            try:
                frame_q.put_nowait(frame)
            except asyncio.QueueFull:
                _log.debug("mesh SSE turn stream queue full")

        async def _runner() -> None:
            serving = None
            if peer is not None:
                from openprogram.runtime.permissions.authority import release_mesh_peer, serve_mesh_peer

                serving = serve_mesh_peer(
                    peer.node_id,
                    peer.display_name,
                    as_owner=OWNER_AUTHORITY_PERMISSION in peer.permissions,
                )
            try:
                await broker.dispatch_streaming_turn(
                    coord,
                    session_id=str(body.get("session_id") or ""),
                    content=str(body.get("content") or ""),
                    target_node_id=str(body["target_node_id"]) if body.get("target_node_id") else None,
                    project_id=str(body["project_id"]) if body.get("project_id") else None,
                    client_msg_id=str(body["client_msg_id"]) if body.get("client_msg_id") else None,
                    visited_path=visited,
                    origin_node_id=req_origin,
                    force_takeover=bool(body.get("force_takeover", False)),
                    on_frame=_on_frame,
                )
            except Exception as exc:
                err_doc = {
                    "frame_type": "error",
                    "session_id": str(body.get("session_id") or ""),
                    "payload": {"error": str(exc) or exc.__class__.__name__},
                }
                await _on_frame(err_doc)
            finally:
                if serving is not None:
                    release_mesh_peer(serving)
                try:
                    frame_q.put_nowait(None)
                except asyncio.QueueFull:
                    _log.debug("mesh SSE sentinel drop on full queue")

        async def _sse():
            task = asyncio.create_task(_runner())
            try:
                while True:
                    item = await frame_q.get()
                    if item is None:
                        break
                    ev_name = _safe_sse_event(item.get("frame_type") or "delta")
                    yield f"event: {ev_name}\ndata: {json.dumps(item, default=str)}\n\n"
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        return StreamingResponse(_sse(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @router.get("/api/mesh/sessions/{session_id}/stream")
    async def get_mesh_session_stream(
        session_id: str,
        request: Request,
        after_seq: int = 0,
        once: bool = True,
    ):
        from openprogram.operations.mesh.turn_stream import get_mesh_turn_stream_broker

        coord = _coord()
        _actor, _peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err

        broker = get_mesh_turn_stream_broker()

        async def _sse():
            sub_id: str | None = None
            q: asyncio.Queue[dict[str, Any] | None] | None = None
            if not once:
                sub_id, q = broker.subscribe_session(session_id)
            seen_keys: set[tuple[str, int]] = set()
            latest_replayed_stid = broker.latest_stream_id(session_id)
            try:
                for frame in broker.replay_session(session_id, after_seq=max(0, int(after_seq))):
                    fk = (str(frame.get("stream_id") or ""), int(frame.get("seq") or 0))
                    seen_keys.add(fk)
                    yield f"event: {_safe_sse_event(frame.get('frame_type'))}\ndata: {json.dumps(frame, default=str)}\n\n"
                if once or q is None:
                    return
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        frame = await asyncio.wait_for(q.get(), timeout=15.0)
                        if frame is None:
                            continue
                        stid_cur = str(frame.get("stream_id") or "")
                        seq_cur = int(frame.get("seq") or 0)
                        if (stid_cur, seq_cur) in seen_keys:
                            continue
                        if latest_replayed_stid and stid_cur == latest_replayed_stid and seq_cur <= after_seq:
                            continue
                        seen_keys.add((stid_cur, seq_cur))
                        if len(seen_keys) > 4096:
                            seen_keys.clear()
                        yield f"event: {_safe_sse_event(frame.get('frame_type'))}\ndata: {json.dumps(frame, default=str)}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                if sub_id is not None:
                    broker.unsubscribe_session(session_id, sub_id)

        return StreamingResponse(_sse(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @router.get("/api/mesh/sessions/{session_id}/stream/catchup")
    async def get_mesh_session_stream_catchup(
        session_id: str,
        request: Request,
        after_seq: int = 0,
        limit: int = 200,
    ):
        from openprogram.operations.mesh.turn_stream import get_mesh_turn_stream_broker

        coord = _coord()
        _actor, _peer, err = await _require_peer_or_owner(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        broker = get_mesh_turn_stream_broker()
        frames = broker.replay_since(session_id, after_seq=after_seq, limit=limit)
        return JSONResponse({
            "session_id": session_id,
            "after_seq": max(0, int(after_seq)),
            "latest_seq": broker.latest_session_seq(session_id),
            "frames": frames,
        })

    @router.post("/api/mesh/mcp/tools/call")
    async def post_mesh_mcp_tool_call(request: Request):
        from openprogram.operations.mesh.capability_proxy import get_local_mcp_tool_executor

        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(
            request,
            coord,
            # Executing a local MCP tool runs with the owner's credentials/host access.
            peer_permission=OWNER_AUTHORITY_PERMISSION,
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request, max_bytes=256 * 1024)
        if perr is not None:
            return perr
        assert body is not None
        sid = str(body.get("server_id") or "").strip()
        tname = str(body.get("tool_name") or "").strip()
        args = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
        if not sid or not tname:
            return JSONResponse({"error": "server_id and tool_name are required"}, status_code=400)
        executor = get_local_mcp_tool_executor()
        if executor is None:
            return JSONResponse({"error": "local MCP tool executor not registered"}, status_code=503)
        try:
            res = executor(sid, tname, args)
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                res = await res
            return JSONResponse({"ok": True, "server_id": sid, "tool_name": tname, "result": res})
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except Exception as exc:
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)

    @router.post("/api/mesh/waits/{wait_id}/resolve")
    async def post_mesh_wait_resolve(wait_id: str, request: Request):
        from openprogram.operations.mesh.approval_bridge import get_mesh_approval_bridge

        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            # The decision is recorded as the owner's and releases the call it approves.
            peer_permission=OWNER_AUTHORITY_PERMISSION,
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        assert actor is not None
        if peer is None:
            from openprogram.state.authority import SCOPED_SPEAKER_KINDS

            if actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS and "*" not in (actor.get("scopes") or ()):
                return JSONResponse({"error": "host_operator_required"}, status_code=403)
            actor_principal = str(actor.get("principal_id") or actor.get("id") or "owner").strip() or "owner"
        else:
            actor_principal = f"mesh:{peer.node_id}/owner"

        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None

        try:
            res = await asyncio.to_thread(
                get_mesh_approval_bridge().handle_incoming_wait_resolution,
                wait_id,
                decision=str(body.get("decision") or ""),
                reason=str(body.get("reason") or ""),
                scope=str(body.get("scope") or "once"),
                actor_principal=actor_principal,
                answer=body.get("answer"),
                peer_node_id=peer.node_id if peer is not None else "",
                coord=coord,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            msg = str(exc)
            code = 409 if ("duplicate_quorum_voter" in msg or "already terminal" in msg) else 400
            return JSONResponse({"error": msg}, status_code=code)

    @router.post("/api/mesh/forward/http")
    async def post_mesh_forward_http(request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        if peer is None:
            return JSONResponse({"error": "peer authentication required"}, status_code=403)
        try:
            res = await coord.handle_forwarded_http(peer, body, app=request.app)
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @router.post("/api/mesh/continuity/ports")
    async def post_mesh_continuity_ports(request: Request):
        """What a peer that looks for developer servers asks this computer."""
        from openprogram.operations.mesh.continuity import collect_listening_ports

        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(
            request, coord, peer_permission="read_projects", operator_scope="mesh:read")
        if err is not None:
            return err
        return JSONResponse({"ports": await asyncio.to_thread(collect_listening_ports, coord.store())})

    @router.post("/api/mesh/continuity/push")
    async def post_mesh_continuity_push(request: Request):
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub

        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request, max_bytes=80 * 1024)
        if perr is not None:
            return perr
        assert body is not None
        if peer is None:
            return JSONResponse({"error": "peer authentication required"}, status_code=403)
        c_kind = str(body.get("kind") or "").strip().lower()
        if c_kind not in {"presence", "lease", "clipboard", "resource_lease", "runtime_snapshot"}:
            return JSONResponse({"error": "unsupported continuity push kind"}, status_code=400)
        c_data = body.get("data")
        if not isinstance(c_data, dict):
            return JSONResponse({"error": "data must be an object"}, status_code=400)
        try:
            res = await asyncio.to_thread(
                get_mesh_continuity_hub().apply_remote_push,
                peer.node_id,
                kind=c_kind,
                data=c_data,
                deleted=bool(body.get("deleted", False)),
                allowed_permissions=peer.permissions,
            )
            return JSONResponse({"ok": True, **res})
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/mesh/projects/{project_id}/git-bundle/export")
    async def post_mesh_project_git_bundle_export(request: Request, project_id: str):
        from openprogram.operations.mesh.remote_ops import export_local_git_bundle

        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_files",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request, max_bytes=64 * 1024)
        if perr is not None:
            return perr
        assert body is not None
        try:
            mc = _parse_int(body.get("max_commits"), 32, minimum=1, maximum=64)
            res = await asyncio.to_thread(
                export_local_git_bundle,
                coord.store(),
                project_id=project_id,
                base_ref=str(body.get("base_ref") or ""),
                max_commits=mc,
                origin_node_id=peer.node_id if peer is not None else None,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (PermissionError,) as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (_BadMeshInput, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    @router.post("/api/mesh/projects/{project_id}/git-bundle/import")
    async def post_mesh_project_git_bundle_import(request: Request, project_id: str):
        from openprogram.operations.mesh.remote_ops import import_local_git_bundle

        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="write_files",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request, max_bytes=2 * 1024 * 1024)
        if perr is not None:
            return perr
        assert body is not None
        try:
            res = await asyncio.to_thread(
                import_local_git_bundle,
                coord.store(),
                project_id=project_id,
                bundle_b64=str(body.get("bundle_b64") or ""),
                target_branch=str(body.get("target_branch") or ""),
                origin_node_id=peer.node_id if peer is not None else None,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    @router.post("/api/mesh/ws/action")
    async def post_mesh_ws_action(request: Request):
        from openprogram.operations.mesh.relay_rpc import dispatch_mesh_ws_action

        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        if peer is None:
            return JSONResponse({"error": "peer authentication required"}, status_code=403)
        body, perr = await _read_json_obj(request, max_bytes=128 * 1024)
        if perr is not None:
            return perr
        assert body is not None
        status_code, payload = await dispatch_mesh_ws_action(peer, body)
        return JSONResponse(payload, status_code=status_code)

    coord_obj = _coord()
    if hasattr(coord_obj, "set_local_asgi_app"):
        coord_obj.set_local_asgi_app(app)
    app.include_router(router)


__all__ = ["register"]
