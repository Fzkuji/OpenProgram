"""Remote project-confined FS, audited remote command exec & atomic session handoff routes."""
from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import quote as _quote

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.routes.identity.mesh import (
    _BadMeshInput,
    _parse_finite_float,
    _parse_int,
    _read_json_obj,
    _require_operator,
    _require_peer_or_operator,
)
from openprogram.operations.mesh.coordinator import (
    MESH_PATH_HEADER,
    MeshCoordinator,
    MeshCoordinatorError,
    _assert_safe_mesh_route_dns,
    get_mesh_coordinator,
)
from openprogram.operations.mesh.remote_ops import (
    accept_session_handoff,
    audit_denied_remote_op,
    dispatch_node_exec,
    dispatch_node_file_op,
    handoff_session,
)
from openprogram.operations.mesh.unified_exec import execute_mesh_uri_op
from openprogram.state.authority import SCOPED_SPEAKER_KINDS

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _is_scoped_key(actor: dict[str, Any] | None) -> bool:
    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def register(app: FastAPI, *, coordinator: MeshCoordinator | None = None) -> None:
    """Mount multi-computer remote FS, audited exec, and session handoff endpoints."""
    router = APIRouter(tags=["mesh"])

    def _coord() -> MeshCoordinator:
        if coordinator is not None:
            return coordinator
        attached = getattr(app.state, "mesh_coordinator", None)
        return attached if isinstance(attached, MeshCoordinator) else get_mesh_coordinator()

    @router.post("/api/mesh/nodes/{node_id}/files/{action}")
    async def post_mesh_node_file_op(node_id: str, action: str, request: Request):
        coord = _coord()
        act = str(action or "").strip().lower()
        op_scope = "mesh:write" if act in {"write", "delete"} else "mesh:read"
        actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope=op_scope)
        if err is not None:
            return err
        assert actor is not None
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        if act not in {"read", "write", "delete", "list", "stat", "grep", "diff", "code-graph", "lsp"}:
            return JSONResponse({"error": f"unsupported file action: {act!r}"}, status_code=400)
        if peer is not None:
            req_perm = "write_files" if act in {"write", "delete"} else "read_files"
            if req_perm not in peer.permissions:
                await asyncio.to_thread(
                    audit_denied_remote_op,
                    f"file_{act}",
                    origin_node_id=peer.node_id,
                    detail=f"missing {req_perm} permission",
                )
                return JSONResponse({"error": f"peer lacks {req_perm} permission"}, status_code=403)
            # Block transitive privilege pivot for mutating writes across third-party nodes
            if act in {"write", "delete"}:
                ident = await asyncio.to_thread(coord.store().get_identity)
                if node_id != ident.node_id:
                    return JSONResponse({"error": "transitive_write_relay_forbidden"}, status_code=403)

        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        pid = str(body.get("project_id") or body.get("mesh_project_id") or "").strip()
        if not pid:
            return JSONResponse({"error": "project_id is required"}, status_code=400)
        try:
            max_bytes = _parse_int(body.get("max_bytes"), 262_144, minimum=1, maximum=524_288)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        raw_path = str(request.headers.get(MESH_PATH_HEADER) or "").strip()
        visited = tuple(p.strip() for p in raw_path.split(",") if p.strip())
        f_opts = dict(body.get("options")) if isinstance(body.get("options"), dict) else {}
        if "fencing_token" in body and "fencing_token" not in f_opts:
            f_opts["fencing_token"] = body.get("fencing_token")
        try:
            res = await dispatch_node_file_op(
                coord,
                node_id=node_id,
                action=act,
                project_id=pid,
                path=str(body.get("path") or ""),
                content=str(body["content"]) if body.get("content") is not None else None,
                pattern=str(body["pattern"]) if body.get("pattern") is not None else None,
                max_bytes=max_bytes,
                options=f_opts or None,
                visited_path=visited,
                origin_node_id=peer.node_id if peer is not None else None,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            err_txt = str(exc)
            status = 409 if "lease conflict" in err_txt.lower() else 403
            return JSONResponse({"error": err_txt}, status_code=status)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, MeshCoordinatorError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/mesh/nodes/{node_id}/exec")
    async def post_mesh_node_exec(node_id: str, request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:admin")
        if err is not None:
            return err
        assert actor is not None
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        if peer is not None:
            if "remote_exec" not in peer.permissions:
                await asyncio.to_thread(
                    audit_denied_remote_op,
                    "remote_exec",
                    origin_node_id=peer.node_id,
                    detail="missing remote_exec opt-in permission",
                )
                return JSONResponse({"error": "peer lacks remote_exec permission"}, status_code=403)
            # Block transitive remote exec relay from peers
            ident = await asyncio.to_thread(coord.store().get_identity)
            if node_id != ident.node_id:
                return JSONResponse({"error": "transitive_exec_relay_forbidden"}, status_code=403)

        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        pid = str(body.get("project_id") or body.get("mesh_project_id") or "").strip()
        command = body.get("command")
        if not pid or not isinstance(command, list) or not command:
            return JSONResponse({"error": "project_id and non-empty command list are required"}, status_code=400)
        try:
            timeout_s = _parse_finite_float(body.get("timeout_s"), 30.0, minimum=1.0, maximum=120.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        raw_path = str(request.headers.get(MESH_PATH_HEADER) or "").strip()
        visited = tuple(p.strip() for p in raw_path.split(",") if p.strip())
        try:
            res = await dispatch_node_exec(
                coord,
                node_id=node_id,
                project_id=pid,
                command=command,
                timeout_s=timeout_s,
                session_id=str(body["session_id"]) if body.get("session_id") else None,
                visited_path=visited,
                origin_node_id=peer.node_id if peer is not None else None,
                capability_lease=body.get("capability_lease") if isinstance(body.get("capability_lease"), dict) else None,
                capability_credentials=(
                    body.get("capability_credentials")
                    if peer is None and isinstance(body.get("capability_credentials"), list)
                    else None
                ),
                trash=body.get("trash"),
            )
            return JSONResponse(res)
        except PermissionError as exc:
            err_txt = str(exc)
            status = 409 if "lease conflict" in err_txt.lower() else 403
            return JSONResponse({"error": err_txt}, status_code=status)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, MeshCoordinatorError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/mesh/nodes/{node_id}/exec/{job_id}")
    async def get_mesh_node_exec_job(node_id: str, job_id: str, request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:read")
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        if ".." in node_id or ".." in job_id or not _SAFE_ID_RE.fullmatch(node_id) or not _SAFE_ID_RE.fullmatch(job_id):
            return JSONResponse({"error": "invalid node_id or job_id"}, status_code=400)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if peer is not None and "remote_exec" not in peer.permissions:
            return JSONResponse({"error": "peer lacks remote_exec permission"}, status_code=403)
        if node_id == ident.node_id:
            job = await asyncio.to_thread(st.get_exec_job, job_id)
            if job is None:
                return JSONResponse({"error": "exec_job_not_found"}, status_code=404)
            return JSONResponse({"job": job})
        raw_path = str(request.headers.get(MESH_PATH_HEADER) or "").strip()
        visited = tuple(p.strip() for p in raw_path.split(",") if p.strip())
        if ident.node_id in visited or len(visited) >= 3:
            return JSONResponse({"error": "forwarding_loop_detected"}, status_code=400)
        target_peer = await asyncio.to_thread(st.get_peer, node_id)
        if target_peer is None or not target_peer.outbound_token:
            return JSONResponse({"error": "peer_not_found"}, status_code=404)
        route = target_peer.active_route or (target_peer.routes[0] if target_peer.routes else None)
        if not route:
            return JSONResponse({"error": "peer_unreachable"}, status_code=502)
        try:
            await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
            next_visited = ",".join((*visited, ident.node_id))
            async with coord._make_client(route, token=target_peer.outbound_token, timeout_s=5.0) as client:
                r = await client.get(
                    f"/api/mesh/nodes/{_quote(node_id, safe='')}/exec/{_quote(job_id, safe='')}",
                    headers={MESH_PATH_HEADER: next_visited},
                )
                try:
                    payload = r.json()
                except Exception:
                    payload = {"error": "invalid_peer_response"}
                return JSONResponse(payload, status_code=r.status_code)
        except Exception:
            return JSONResponse({"error": "peer_unreachable"}, status_code=502)

    @router.get("/api/mesh/exec/jobs")
    async def list_mesh_exec_jobs(request: Request, limit: int = 50):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        jobs = await asyncio.to_thread(_coord().store().list_exec_jobs, limit=max(1, min(int(limit), 200)))
        return JSONResponse({"jobs": jobs})

    @router.post("/api/mesh/sessions/{session_id}/handoff")
    async def post_mesh_session_handoff(session_id: str, request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        target_nid = str(body.get("target_node_id") or "").strip()
        if not target_nid:
            return JSONResponse({"error": "target_node_id is required"}, status_code=400)
        try:
            res = await handoff_session(
                _coord(),
                session_id=session_id,
                target_node_id=target_nid,
                include_git_diff=bool(body.get("include_git_diff", True)),
                apply_patch=bool(body.get("apply_patch", False)),
            )
            return JSONResponse(res)
        except PermissionError as exc:
            err_txt = str(exc)
            status = 409 if "lease conflict" in err_txt.lower() else 403
            return JSONResponse({"error": err_txt}, status_code=status)
        except MeshCoordinatorError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/mesh/sessions/{session_id}/handoff/accept")
    async def post_mesh_session_handoff_accept(session_id: str, request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="send_messages",
            operator_scope="mesh:admin",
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
        if peer is not None and bool(body.get("apply_patch", False)) and "write_files" not in peer.permissions:
            await asyncio.to_thread(
                audit_denied_remote_op,
                "handoff_apply_patch",
                origin_node_id=peer.node_id,
                detail="missing write_files permission for apply_patch handoff",
            )
            return JSONResponse({"error": "peer lacks write_files permission for apply_patch"}, status_code=403)
        from_nid = peer.node_id if peer is not None else str(body.get("from_node_id") or "").strip()
        if not from_nid:
            return JSONResponse({"error": "from_node_id is required"}, status_code=400)
        try:
            res = await accept_session_handoff(
                coord,
                session_id=session_id,
                from_node_id=from_nid,
                payload=body,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            err_txt = str(exc)
            status = 409 if "lease conflict" in err_txt.lower() else 403
            return JSONResponse({"error": err_txt}, status_code=status)
        except (ValueError, MeshCoordinatorError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/mesh/handoffs")
    async def get_mesh_handoffs(request: Request, session_id: str | None = None, limit: int = 50):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        items = await asyncio.to_thread(
            coord.store().list_handoffs,
            session_id=session_id,
            limit=max(1, min(int(limit), 200)),
        )
        return JSONResponse({"handoffs": items})

    @router.post("/api/mesh/uri/op")
    async def post_mesh_uri_op(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        uri = str(body.get("uri") or "").strip()
        act = str(body.get("action") or "").strip().lower()
        if not uri or act not in {"read", "write", "list", "stat", "grep", "diff", "exec"}:
            return JSONResponse({"error": "valid mesh:// uri and action are required"}, status_code=400)
        if act == "write":
            _, werr = _require_operator(request, required_scope="mesh:write")
            if werr is not None:
                return werr
        elif act == "exec":
            _, xerr = _require_operator(request, required_scope="mesh:admin")
            if xerr is not None:
                return xerr
        try:
            timeout_s = _parse_finite_float(body.get("timeout_s"), 30.0, minimum=1.0, maximum=120.0)
            max_bytes = _parse_int(body.get("max_bytes"), 262_144, minimum=1, maximum=524_288)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            res = await execute_mesh_uri_op(
                _coord(),
                uri,
                action=act,
                content=str(body["content"]) if body.get("content") is not None else None,
                pattern=str(body["pattern"]) if body.get("pattern") is not None else None,
                command=body.get("command"),
                timeout_s=timeout_s,
                max_bytes=max_bytes,
                session_id=str(body["session_id"]) if body.get("session_id") else None,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            err_txt = str(exc)
            status = 409 if "lease conflict" in err_txt.lower() else 403
            return JSONResponse({"error": err_txt}, status_code=status)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, MeshCoordinatorError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    app.include_router(router)


__all__ = ["register"]
