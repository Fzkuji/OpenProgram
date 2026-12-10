"""REST & WebSocket endpoints for multi-user session collaboration, steering leases & quorums."""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.operations.collab.hub import get_collab_hub
from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope
from openprogram.state.session_collab import (
    COLLAB_ROLES,
    get_session_collab_store,
)

_MAX_COLLAB_BODY_BYTES = 256 * 1024


def _caller_tenant(actor: dict[str, Any] | None) -> tuple[str, str | None, bool, str]:
    if not isinstance(actor, dict):
        return "default", None, True, "owner"
    ws = str(actor.get("workspace_id") or "default").strip() or "default"
    org = (
        str(actor.get("org_id")).strip()
        if isinstance(actor.get("org_id"), str) and actor.get("org_id").strip()
        else None
    )
    unrestricted = actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS or "*" in (actor.get("scopes") or ())
    principal = str(actor.get("principal_id") or actor.get("id") or "owner")
    return ws, org, unrestricted, principal


def _authorize_any(request: Request, *scopes: str) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    last_code = 403
    for scope in scopes:
        actor, _session, err_code = authorize_route_actor(request, scope)
        if err_code == 0 and actor is not None:
            return actor, None
        if err_code == 401:
            last_code = 401
    return None, JSONResponse({"error": "unauthorized" if last_code == 401 else "forbidden"}, status_code=last_code)


async def _json_obj(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw_cl = request.headers.get("content-length")
    if raw_cl and raw_cl.strip().isdigit() and int(raw_cl.strip()) > _MAX_COLLAB_BODY_BYTES:
        return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > _MAX_COLLAB_BODY_BYTES:
            return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
        buf.extend(chunk)
    raw = bytes(buf)
    if not raw or not raw.strip():
        return {}, None
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(obj, dict):
        return None, JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    return obj, None


def _parse_pos_int(val: Any, default: int, *, field: str, min_val: int = 1, max_val: int = 1_000_000) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"{field} must be an integer")
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc
    return max(min_val, min(num, max_val))


def _parse_finite_float(
    val: Any,
    default: float,
    *,
    field: str,
    min_val: float = 0.0,
    max_val: float = 86_400.0,
) -> float:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"{field} must be a finite number")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field} must be finite")
    return max(min_val, min(num, max_val))


def _can_access_session(session_id: str, principal_id: str, unrestricted: bool, *, min_role: str = "viewer") -> bool:
    if unrestricted:
        return True
    return get_session_collab_store().can_principal_access(session_id, principal_id, min_role=min_role)


def _ws_has_any_scope(authority: dict[str, Any], *scopes: str) -> bool:
    if authority.get("speaker_kind") not in SCOPED_SPEAKER_KINDS:
        return True
    return any(authority_has_scope(authority, s) for s in scopes)


def register(app) -> None:
    """Mount Wave 22E collaborative workspace, steering lease & approval quorum routes."""
    router = APIRouter(tags=["execution"])

    @router.post("/api/sessions/{session_id}/collaborators")
    async def add_collaborator_or_invite_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "workspaces:*")
        if err is not None:
            return err
        ws, org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="owner"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        req_ws = body.get("workspace_id")
        if isinstance(req_ws, str) and req_ws.strip():
            if not unrestricted and req_ws.strip() != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws.strip()

        role = str(body.get("role") or "viewer").strip()
        if role not in COLLAB_ROLES:
            return JSONResponse({"error": f"invalid collaborator role: {role!r}"}, status_code=400)

        st = get_session_collab_store()
        if body.get("create_invite"):
            try:
                max_uses = _parse_pos_int(body.get("max_uses"), 1, field="max_uses", max_val=1000)
                ttl_s = _parse_finite_float(body.get("ttl_s"), 3600.0, field="ttl_s", min_val=10.0, max_val=2_592_000.0)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            inv = await asyncio.to_thread(
                st.create_share_invite,
                session_id,
                role=role,
                workspace_id=ws,
                org_id=org,
                created_by=principal,
                max_uses=max_uses,
                ttl_s=ttl_s,
            )
            return JSONResponse({"invite": inv}, status_code=201)

        target_principal = str(body.get("principal_id") or "").strip()
        if not target_principal:
            return JSONResponse({"error": "principal_id is required"}, status_code=400)
        exp = body.get("expires_at")
        try:
            eff_exp = _parse_finite_float(exp, 0.0, field="expires_at", min_val=0.0, max_val=1e12) if exp is not None else None
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        collab = await asyncio.to_thread(
            st.add_collaborator,
            session_id,
            target_principal,
            role,
            workspace_id=ws,
            org_id=org,
            granted_by=principal,
            expires_at=eff_exp,
        )
        get_collab_hub().publish_event(session_id, {"type": "collab.member_added", "collaborator": collab})
        return JSONResponse({"collaborator": collab}, status_code=201)

    @router.post("/api/sessions/{session_id}/invites/redeem")
    async def redeem_invite_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:read", "executions:write", "read:*")
        if err is not None:
            return err
        _ws, _org, unrestricted, principal = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        raw_token = str(body.get("invite_token") or "").strip()
        target_principal = str(body.get("principal_id") or principal).strip() if unrestricted else principal
        try:
            collab = await asyncio.to_thread(
                get_session_collab_store().redeem_share_invite,
                session_id,
                raw_token,
                principal_id=target_principal,
            )
            return JSONResponse({"collaborator": collab}, status_code=200)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    @router.get("/api/sessions/{session_id}/collaborators")
    async def list_collaborators_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="viewer"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        items = await asyncio.to_thread(
            get_session_collab_store().list_collaborators,
            session_id,
            workspace_id=None if unrestricted else ws,
        )
        return JSONResponse({"collaborators": items})

    @router.delete("/api/sessions/{session_id}/collaborators/{principal_id:path}")
    async def remove_collaborator_route(session_id: str, principal_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "workspaces:*")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="owner"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        removed = await asyncio.to_thread(
            get_session_collab_store().remove_collaborator,
            session_id,
            principal_id,
            workspace_id=None if unrestricted else ws,
        )
        if not removed:
            return JSONResponse({"error": "collaborator_not_found"}, status_code=404)
        get_collab_hub().publish_event(
            session_id,
            {"type": "collab.member_removed", "principal_id": principal_id},
        )
        return JSONResponse({"removed": True, "principal_id": principal_id})

    @router.get("/api/sessions/{session_id}/steering")
    async def get_steering_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        _ws, _org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="viewer"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        lease = await asyncio.to_thread(get_session_collab_store().get_steering_lease, session_id)
        return JSONResponse({"steering": lease})

    @router.post("/api/sessions/{session_id}/steering/acquire")
    async def acquire_steering_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        node_id = str(body.get("node_id") or "local").strip() or "local"
        try:
            ttl_s = _parse_finite_float(body.get("ttl_s"), 60.0, field="ttl_s", min_val=5.0, max_val=600.0)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        can_force = unrestricted or _can_access_session(session_id, principal, False, min_role="owner")
        force = bool(body.get("force", False)) and can_force
        try:
            acquired, lease = await asyncio.to_thread(
                get_collab_hub().acquire_steering,
                session_id,
                principal_id=principal,
                node_id=node_id,
                workspace_id=ws,
                ttl_s=ttl_s,
                force=force,
                is_owner=unrestricted,
            )
            if not acquired:
                return JSONResponse({"error": "steering_lease_conflict", "steering": lease}, status_code=409)
            return JSONResponse({"acquired": True, "steering": lease})
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    @router.post("/api/sessions/{session_id}/steering/release")
    async def release_steering_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="co_pilot"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        raw_ft = body.get("fencing_token")
        try:
            ft = _parse_pos_int(raw_ft, 0, field="fencing_token", min_val=0) if raw_ft is not None else None
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        can_force = unrestricted or _can_access_session(session_id, principal, False, min_role="owner")
        try:
            lease = await asyncio.to_thread(
                get_collab_hub().release_steering,
                session_id,
                principal_id=principal,
                fencing_token=ft,
                force=bool(body.get("force", False)) and can_force,
                workspace_id=ws,
            )
            return JSONResponse({"steering": lease})
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    @router.post("/api/sessions/{session_id}/steering/handoff")
    async def handoff_steering_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="co_pilot"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        to_pid = str(body.get("to_principal_id") or "").strip()
        if not to_pid:
            return JSONResponse({"error": "to_principal_id is required"}, status_code=400)
        try:
            ttl_s = _parse_finite_float(body.get("ttl_s"), 60.0, field="ttl_s", min_val=5.0, max_val=600.0)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        can_force = unrestricted or _can_access_session(session_id, principal, False, min_role="owner")
        try:
            lease = await asyncio.to_thread(
                get_collab_hub().handoff_steering,
                session_id,
                from_principal_id=principal,
                to_principal_id=to_pid,
                to_node_id=str(body.get("to_node_id") or "local"),
                workspace_id=ws,
                ttl_s=ttl_s,
                force=bool(body.get("force", False)) and can_force,
                allow_non_member=unrestricted,
            )
            return JSONResponse({"steering": lease})
        except PermissionError as exc:
            code = 409 if "held_by_other" in str(exc) else 403
            return JSONResponse({"error": str(exc)}, status_code=code)

    @router.post("/api/sessions/{session_id}/comments")
    async def add_diff_comment_route(session_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "executions:read")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="viewer"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        try:
            line_num = _parse_pos_int(body.get("line_number"), 1, field="line_number", min_val=1, max_val=10_000_000)
            cmt = await asyncio.to_thread(
                get_collab_hub().add_comment,
                session_id,
                author_principal=principal,
                file_path=str(body.get("file_path") or ""),
                line_number=line_num,
                body=str(body.get("body") or ""),
                workspace_id=ws,
            )
            return JSONResponse({"comment": cmt}, status_code=201)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/sessions/{session_id}/comments")
    async def list_diff_comments_route(session_id: str, request: Request, limit: int = 200):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        _ws, _org, unrestricted, principal = _caller_tenant(actor)
        if not _can_access_session(session_id, principal, unrestricted, min_role="viewer"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        cmts = await asyncio.to_thread(get_session_collab_store().list_diff_comments, session_id, limit=limit)
        return JSONResponse({"comments": cmts})

    @router.post("/api/approvals/{approval_id}/quorum")
    async def open_quorum_route(approval_id: str, request: Request):
        actor, err = _authorize_any(request, "approvals:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted, principal = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        req_ws = body.get("workspace_id")
        if isinstance(req_ws, str) and req_ws.strip():
            if not unrestricted and req_ws.strip() != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws.strip()
        target_sid = str(body.get("session_id") or "").strip() or None
        if target_sid and not _can_access_session(target_sid, principal, unrestricted, min_role="approver"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        policy_min = 1
        try:
            from openprogram.runtime.execution import DurableWaitStore, default_store
            from openprogram.runtime.execution.waits import (
                resolve_wait_requester_actor,
                resolve_wait_workspace_id,
            )
            from openprogram.runtime.permissions.approvals.quorum import QuorumApprovalEvaluator

            est = default_store()
            wrec = DurableWaitStore(est).get_wait(approval_id)
            if wrec is not None:
                ex_rec = est.get_execution(wrec.execution_id)
                ex_ws = resolve_wait_workspace_id(wrec, ex_rec)
                if not unrestricted and ex_ws != ws:
                    return JSONResponse({"error": "quorum_wait_forbidden"}, status_code=403)
                wait_sid = getattr(ex_rec, "session_id", None) if ex_rec is not None else None
                if wait_sid and not _can_access_session(wait_sid, principal, unrestricted, min_role="approver"):
                    return JSONResponse({"error": "quorum_wait_forbidden"}, status_code=403)
                target_sid = target_sid or wait_sid
                if wrec.kind in {"approval", "confirm"}:
                    req_doc = dict(wrec.request) if isinstance(wrec.request, dict) else {}
                    policy_min = QuorumApprovalEvaluator().check_policy_quorum(
                        actor=resolve_wait_requester_actor(wrec, actor),
                        action=str(req_doc.get("tool") or req_doc.get("action") or wrec.kind),
                        resource=req_doc,
                        workspace_id=ex_ws,
                        org_id=org,
                    )
        except Exception as exc:
            return JSONResponse({"error": f"wait verification failed: {exc}"}, status_code=400)
        try:
            min_required = max(1 if unrestricted and policy_min < 2 else 2, policy_min)
            raw_req = body.get("required_approvals")
            if raw_req is not None and not isinstance(raw_req, bool):
                try:
                    parsed_req = int(raw_req)
                except (TypeError, ValueError) as exc:
                    raise ValueError("required_approvals must be an integer") from exc
                if parsed_req < min_required:
                    return JSONResponse(
                        {"error": f"required_approvals must be >= {min_required}"},
                        status_code=403,
                    )
            req_approvals = _parse_pos_int(raw_req, max(2, min_required), field="required_approvals", min_val=min_required, max_val=20)
            distinct_only = bool(body.get("distinct_principals_only", True))
            if not unrestricted and not distinct_only:
                return JSONResponse({"error": "distinct_principals_only cannot be disabled"}, status_code=403)
            raw_roles = body.get("eligible_roles") or ("approver", "owner")
            if not unrestricted:
                if (
                    not isinstance(raw_roles, (list, tuple))
                    or not raw_roles
                    or any(str(r) not in {"approver", "owner"} for r in raw_roles)
                ):
                    return JSONResponse({"error": "eligible_roles restricted to approver and owner"}, status_code=403)
            ttl_s = (
                _parse_finite_float(body.get("ttl_s"), 600.0, field="ttl_s", min_val=10.0, max_val=2_592_000.0)
                if body.get("ttl_s") is not None
                else None
            )
            rec = await asyncio.to_thread(
                get_collab_hub().open_quorum,
                approval_id=approval_id,
                workspace_id=ws,
                org_id=org,
                session_id=target_sid,
                execution_id=body.get("execution_id"),
                action_summary=str(body.get("action_summary") or ""),
                required_approvals=req_approvals,
                distinct_principals_only=distinct_only,
                eligible_roles=raw_roles,
                created_by=principal,
                ttl_s=ttl_s,
            )
            return JSONResponse({"quorum": rec}, status_code=201)
        except ValueError as exc:
            msg = str(exc)
            code = 409 if "quorum_already_exists" in msg else 400
            return JSONResponse({"error": msg}, status_code=code)

    @router.post("/api/approvals/{approval_id}/vote")
    async def vote_quorum_route(approval_id: str, request: Request):
        actor, err = _authorize_any(request, "approvals:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        decision = str(body.get("decision") or "").strip().lower()
        explicit_role = "owner" if unrestricted else None
        try:
            res = await asyncio.to_thread(
                get_collab_hub().vote_quorum,
                approval_id,
                principal_id=principal,
                decision=decision,
                role=explicit_role,
                comment=str(body.get("comment") or ""),
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError:
            return JSONResponse({"error": "quorum_not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            msg = str(exc)
            code = 409 if ("duplicate_quorum_voter" in msg or "already terminal" in msg) else 400
            return JSONResponse({"error": msg}, status_code=code)

    @router.get("/api/approvals/{approval_id}/quorum")
    async def get_quorum_route(approval_id: str, request: Request):
        actor, err = _authorize_any(request, "approvals:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = _caller_tenant(actor)
        rec = await asyncio.to_thread(
            get_session_collab_store().get_quorum,
            approval_id,
            workspace_id=None if unrestricted else ws,
        )
        if rec is None:
            return JSONResponse({"error": "quorum_not_found"}, status_code=404)
        return JSONResponse({"quorum": rec})

    @router.websocket("/api/sessions/{session_id}/collab")
    async def session_collab_ws(websocket: WebSocket, session_id: str):
        authority = (websocket.scope.get("state") or {}).get("authority")
        if not isinstance(authority, dict) or not authority:
            await websocket.close(code=4401)
            return
        if not _ws_has_any_scope(authority, "executions:read", "executions:write", "read:*"):
            await websocket.close(code=4403)
            return
        ws, _org, unrestricted, principal = _caller_tenant(authority)
        if not _can_access_session(session_id, principal, unrestricted, min_role="viewer"):
            await websocket.close(code=4403)
            return
        can_comment = unrestricted or (
            _ws_has_any_scope(authority, "executions:write")
            and _can_access_session(session_id, principal, False, min_role="co_pilot")
        )

        node_id = str(websocket.query_params.get("node_id") or "local").strip() or "local"
        hub = get_collab_hub()
        st = get_session_collab_store()
        await websocket.accept()
        sub_id, queue = hub.subscribe(session_id)
        try:
            raw_after = websocket.query_params.get("after_seq")
            init_seq = await asyncio.to_thread(hub.current_seq, session_id)
            presence = await asyncio.to_thread(
                hub.update_presence,
                session_id,
                principal_id=principal,
                node_id=node_id,
                display_name=principal,
            )
            steering = await asyncio.to_thread(st.get_steering_lease, session_id)
            comments = await asyncio.to_thread(st.list_diff_comments, session_id)
            await websocket.send_json({
                "type": "collab.init",
                "session_id": session_id,
                "seq": init_seq,
                "presence": presence,
                "steering": steering,
                "comments": comments,
            })

            ha_cursor = init_seq
            if raw_after is not None:
                try:
                    start_after = max(0, int(raw_after))
                except ValueError:
                    start_after = 0
                replayed = await asyncio.to_thread(hub.replay_events, session_id, after_seq=start_after)
                ha_cursor = start_after
                for item in replayed:
                    seq_val = int(item.get("seq") or 0)
                    if seq_val > ha_cursor:
                        ha_cursor = seq_val
                    await websocket.send_json(item)
                    if (
                        not unrestricted
                        and isinstance(item, dict)
                        and item.get("type") == "collab.member_removed"
                        and item.get("principal_id") == principal
                    ):
                        await websocket.close(code=4403)
                        return
                if init_seq > ha_cursor:
                    ha_cursor = init_seq

            async def _sender() -> None:
                while True:
                    ev = await queue.get()
                    if isinstance(ev, dict) and ev.get("type") == "collab.evicted":
                        await websocket.close(code=4408)
                        return
                    await websocket.send_json(ev)
                    if (
                        not unrestricted
                        and isinstance(ev, dict)
                        and ev.get("type") == "collab.member_removed"
                        and ev.get("principal_id") == principal
                    ):
                        await websocket.close(code=4403)
                        return

            async def _ha_tailer() -> None:
                nonlocal ha_cursor
                backoff_s = 0.15
                while True:
                    await asyncio.sleep(backoff_s)
                    try:
                        if not unrestricted and not await asyncio.to_thread(
                            _can_access_session, session_id, principal, False, min_role="viewer"
                        ):
                            await queue.put({"type": "collab.member_removed", "principal_id": principal})
                            return
                        next_seq, remote_events = await asyncio.to_thread(
                            hub.poll_remote_events,
                            session_id,
                            after_seq=ha_cursor,
                        )
                        if next_seq > ha_cursor:
                            ha_cursor = next_seq
                        for item in remote_events:
                            await queue.put(item)
                        backoff_s = 0.15
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        backoff_s = min(5.0, max(0.5, backoff_s * 2.0))

            send_task = asyncio.create_task(_sender())
            ha_task = asyncio.create_task(_ha_tailer())
            try:
                while True:
                    msg = await websocket.receive_json()
                    if not isinstance(msg, dict):
                        continue
                    mtype = str(msg.get("type") or "").strip().lower()
                    if mtype == "ping":
                        await websocket.send_json({"type": "pong"})
                    elif mtype == "presence":
                        if not unrestricted and not await asyncio.to_thread(
                            _can_access_session, session_id, principal, False, min_role="viewer"
                        ):
                            await websocket.close(code=4403)
                            break
                        await asyncio.to_thread(
                            hub.update_presence,
                            session_id,
                            principal_id=principal,
                            node_id=node_id,
                            display_name=str(msg.get("display_name") or principal),
                            active_surface=str(msg.get("active_surface") or "chat"),
                            active_file=msg.get("active_file"),
                            cursor_line=msg.get("cursor_line"),
                            follow_principal_id=msg.get("follow_principal_id"),
                        )
                    elif mtype == "comment":
                        if not unrestricted:
                            still_co = await asyncio.to_thread(
                                _can_access_session, session_id, principal, False, min_role="co_pilot"
                            )
                            if not still_co:
                                await websocket.send_json({"type": "error", "error": "read_only_connection"})
                                if not await asyncio.to_thread(
                                    _can_access_session, session_id, principal, False, min_role="viewer"
                                ):
                                    await websocket.close(code=4403)
                                    break
                                continue
                        elif not can_comment:
                            await websocket.send_json({"type": "error", "error": "read_only_connection"})
                            continue
                        try:
                            line_num = _parse_pos_int(msg.get("line_number"), 1, field="line_number", min_val=1, max_val=10_000_000)
                        except ValueError as exc:
                            await websocket.send_json({"type": "error", "error": str(exc)})
                            continue
                        await asyncio.to_thread(
                            hub.add_comment,
                            session_id,
                            author_principal=principal,
                            file_path=str(msg.get("file_path") or ""),
                            line_number=line_num,
                            body=str(msg.get("body") or ""),
                            workspace_id=ws,
                        )
            except WebSocketDisconnect:
                pass
            finally:
                send_task.cancel()
                ha_task.cancel()
                with contextlib.suppress(BaseException):
                    await send_task
                with contextlib.suppress(BaseException):
                    await ha_task
        finally:
            hub.unsubscribe(session_id, sub_id)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(hub.remove_presence, session_id, principal_id=principal, node_id=node_id)

    app.include_router(router)


__all__ = ["register"]
