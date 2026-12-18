"""REST & WebSocket routes for Sandbox & Mesh Visual Browser/Desktop & Human Takeover."""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.interfaces.server.routes.execution.sandboxes import _enforce_sandbox_abac
from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope
from openprogram.state.sandbox.visual_sessions import get_visual_session_store

_MAX_VISUAL_BODY_BYTES = 256 * 1024


def get_visual_session_manager():
    """The visual session manager, imported on first use: it loads the mesh and
    its cryptography, about 130 modules the Worker need not load to bind."""
    from openprogram.operations.visual_session_manager import get_visual_session_manager as manager

    return manager()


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
    if raw_cl and raw_cl.strip().isdigit() and int(raw_cl.strip()) > _MAX_VISUAL_BODY_BYTES:
        return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > _MAX_VISUAL_BODY_BYTES:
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


def _map_err(exc: Exception) -> JSONResponse:
    if isinstance(exc, FileNotFoundError):
        return JSONResponse({"error": str(exc)}, status_code=404)
    if isinstance(exc, PermissionError):
        msg = str(exc)
        if "human_takeover_active" in msg:
            return JSONResponse({"error": msg}, status_code=409)
        return JSONResponse({"error": msg}, status_code=403)
    if isinstance(exc, (ValueError, KeyError)):
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"error": str(exc)}, status_code=500)


def _ws_has_any_scope(authority: dict[str, Any], *scopes: str) -> bool:
    if authority.get("speaker_kind") not in SCOPED_SPEAKER_KINDS:
        return True
    return any(authority_has_scope(authority, s) for s in scopes)


def _verify_execution_ownership(
    execution_id: str,
    actor: dict[str, Any] | None,
    ws: str | None,
    unrestricted: bool,
    *,
    session_id: str | None = None,
) -> JSONResponse | None:
    """Ensure a caller binding an execution_id holds executions:write and same-workspace ownership."""
    if not unrestricted and (not isinstance(actor, dict) or not _ws_has_any_scope(actor, "executions:write")):
        return JSONResponse({"error": "forbidden: executions:write required to bind execution_id"}, status_code=403)
    from openprogram.runtime.execution.projections.public import project_id_for_session
    from openprogram.runtime.execution.store import ExecutionStore
    from openprogram.state.paths import get_run_state_path

    wstore = get_visual_session_manager()._resolve_wait_store()
    estore = wstore.executions if wstore is not None else ExecutionStore(get_run_state_path())
    exec_rec = estore.get_execution(str(execution_id))
    if exec_rec is None:
        return JSONResponse({"error": f"execution {execution_id!r} not found"}, status_code=404)
    if session_id and exec_rec.session_id != session_id:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    exec_ws = project_id_for_session(exec_rec.session_id)
    if not unrestricted and ws and exec_ws != ws:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return None


def register(app) -> None:
    """Mount Wave 22D Visual Browser/Desktop & Human Takeover endpoints."""
    router = APIRouter(tags=["execution"])

    @router.post("/api/visual-sessions")
    async def create_visual_session_route(request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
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

        host_kind = str(body.get("host_kind") or "sandbox").strip()
        if host_kind == "mesh_node" and not unrestricted:
            return JSONResponse({"error": "host_operator_required"}, status_code=403)

        raw_exec_id = body.get("execution_id")
        if raw_exec_id:
            exec_err = await asyncio.to_thread(
                _verify_execution_ownership,
                str(raw_exec_id),
                actor,
                ws,
                unrestricted,
                session_id=str(body["session_id"]) if body.get("session_id") else None,
            )
            if exec_err is not None:
                return exec_err

        abac_err = await _enforce_sandbox_abac(
            actor,
            action="visual:create",
            resource={
                "host_kind": host_kind,
                "sandbox_id": body.get("sandbox_id"),
                "node_id": body.get("node_id"),
                "mode": body.get("mode", "cdp_browser"),
            },
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err

        try:
            res = await asyncio.to_thread(
                get_visual_session_manager().open_session,
                workspace_id=ws,
                org_id=org,
                host_kind=host_kind,
                sandbox_id=body.get("sandbox_id"),
                node_id=body.get("node_id"),
                mode=str(body.get("mode") or "cdp_browser"),
                profile_volume_id=body.get("profile_volume_id"),
                viewport_width=int(body.get("viewport_width") or 1280),
                viewport_height=int(body.get("viewport_height") or 800),
                initial_url=body.get("initial_url"),
                session_id=body.get("session_id"),
                execution_id=str(raw_exec_id) if raw_exec_id else None,
                actor_principal=principal,
            )
            return JSONResponse(res, status_code=201)
        except Exception as exc:
            return _map_err(exc)

    @router.get("/api/visual-sessions")
    async def list_visual_sessions_route(
        request: Request,
        status: str | None = None,
        host_kind: str | None = None,
        limit: int = 100,
    ):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = _caller_tenant(actor)
        rows = await asyncio.to_thread(
            get_visual_session_store().list_sessions,
            workspace_id=None if unrestricted else ws,
            status=status.strip() if isinstance(status, str) and status.strip() else None,
            host_kind=host_kind.strip() if isinstance(host_kind, str) and host_kind.strip() else None,
            limit=limit,
        )
        return JSONResponse({"sessions": rows})

    @router.get("/api/visual-sessions/{visual_id}")
    async def get_visual_session_route(visual_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = _caller_tenant(actor)
        sess = await asyncio.to_thread(
            get_visual_session_store().get_session,
            visual_id,
            workspace_id=None if unrestricted else ws,
        )
        if sess is None:
            return JSONResponse({"error": "visual_session_not_found"}, status_code=404)
        return JSONResponse({"session": sess})

    @router.delete("/api/visual-sessions/{visual_id}")
    async def delete_visual_session_route(visual_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted, principal = _caller_tenant(actor)
        closed = await asyncio.to_thread(
            get_visual_session_manager().close_session,
            visual_id,
            workspace_id=None if unrestricted else ws,
            actor_principal=principal,
        )
        if closed is None:
            return JSONResponse({"error": "visual_session_not_found"}, status_code=404)
        return JSONResponse({"session": closed})

    @router.post("/api/visual-sessions/{visual_id}/action")
    async def visual_session_action_route(visual_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted, principal = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        action = str(body.get("action") or "").strip()
        if not action:
            return JSONResponse({"error": "action is required"}, status_code=400)
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        actor_kind = str(body.get("actor") or "agent").strip().lower()
        if actor_kind not in {"agent", "human"}:
            return JSONResponse({"error": "invalid actor"}, status_code=400)
        if actor_kind == "human" and not unrestricted:
            raw_tok = str(request.headers.get("x-openprogram-takeover-token") or "").strip()
            verified = (
                await asyncio.to_thread(get_visual_session_store().verify_takeover_token, visual_id, raw_tok)
                if raw_tok
                else None
            )
            if verified is None or str(verified.get("workspace_id") or "default") != ws:
                return JSONResponse(
                    {"error": "human_actor_requires_owner_or_takeover_token"},
                    status_code=403,
                )

        abac_err = await _enforce_sandbox_abac(
            actor,
            action="visual:act",
            resource={"visual_id": visual_id, "action": action},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err

        try:
            res = await asyncio.to_thread(
                get_visual_session_manager().execute_action,
                visual_id,
                action=action,
                args=args,
                actor=actor_kind,
                actor_principal=principal,
                workspace_id=None if unrestricted else ws,
                session_id=body.get("session_id"),
                org_id=org,
            )
            return JSONResponse(res)
        except Exception as exc:
            return _map_err(exc)

    @router.post("/api/visual-sessions/{visual_id}/snapshot")
    async def visual_session_snapshot_route(visual_id: str, request: Request):
        actor, err = _authorize_any(
            request, "sandboxes:manage", "sandboxes:read", "executions:read", "executions:write", "read:*"
        )
        if err is not None:
            return err
        ws, org, unrestricted, principal = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        try:
            res = await asyncio.to_thread(
                get_visual_session_manager().capture_snapshot,
                visual_id,
                workspace_id=None if unrestricted else ws,
                session_id=body.get("session_id"),
                org_id=org,
                actor="agent",
                actor_principal=principal,
            )
            return JSONResponse(res)
        except Exception as exc:
            return _map_err(exc)

    @router.post("/api/visual-sessions/{visual_id}/takeover")
    async def visual_session_takeover_route(visual_id: str, request: Request):
        raw_takeover_token = str(request.headers.get("x-openprogram-takeover-token") or "").strip()
        actor = None
        owner_authenticated = False
        ws: str | None = None
        principal = "human_takeover_token"
        has_auth_hdr = bool(request.headers.get("authorization") or request.headers.get("x-api-key"))

        can_request_takeover = False
        unrestricted = False
        if has_auth_hdr or not raw_takeover_token:
            actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
            if err is not None:
                return err
            ws, _org, unrestricted, principal = _caller_tenant(actor)
            ws = None if unrestricted else ws
            owner_authenticated = unrestricted
            can_request_takeover = True

        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        op = str(body.get("action") or "request").strip().lower()
        mgr = get_visual_session_manager()

        if op == "request":
            if not can_request_takeover:
                return JSONResponse({"error": "takeover token cannot request a new takeover"}, status_code=403)
            raw_base = str(body.get("base_url") or "").strip() if actor is not None and unrestricted else ""
            if raw_base:
                from urllib.parse import urlsplit as _urlsplit

                _bp = _urlsplit(raw_base)
                if _bp.scheme.lower() not in {"http", "https"} or not _bp.netloc or _bp.username or _bp.password:
                    return JSONResponse({"error": "invalid base_url"}, status_code=400)
            req_exec_id = str(body["execution_id"]).strip() if body.get("execution_id") else None
            if req_exec_id:
                exec_err = await asyncio.to_thread(
                    _verify_execution_ownership,
                    req_exec_id,
                    actor,
                    ws,
                    unrestricted,
                )
                if exec_err is not None:
                    return exec_err
            try:
                raw_gen = body.get("generation")
                if isinstance(raw_gen, bool):
                    raise ValueError("generation must be an integer")
                generation = int(raw_gen) if raw_gen is not None else None
                raw_ttl = body.get("ttl_s")
                if isinstance(raw_ttl, bool):
                    raise ValueError("ttl_s must be numeric")
                ttl_s = float(raw_ttl) if raw_ttl is not None else 900.0
                if not math.isfinite(ttl_s):
                    raise ValueError("ttl_s must be finite")
            except (TypeError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            try:
                res = await asyncio.to_thread(
                    mgr.request_human_takeover,
                    visual_id,
                    reason=str(body.get("reason") or "Human verification required"),
                    ttl_s=ttl_s,
                    workspace_id=ws,
                    base_url=raw_base,
                    execution_id=req_exec_id,
                    attempt_id=str(body["attempt_id"]) if body.get("attempt_id") else None,
                    generation=generation,
                    actor_principal=principal,
                )
                return JSONResponse(res)
            except Exception as exc:
                return _map_err(exc)

        if op == "claim":
            try:
                res = await asyncio.to_thread(
                    mgr.claim_human_takeover,
                    visual_id,
                    takeover_token=raw_takeover_token or None,
                    actor_principal=principal,
                    workspace_id=ws,
                    owner_authenticated=owner_authenticated,
                )
                return JSONResponse(res)
            except Exception as exc:
                if isinstance(exc, PermissionError):
                    return JSONResponse({"error": str(exc)}, status_code=401)
                return _map_err(exc)

        if op in {"complete", "handback", "cancel"}:
            try:
                res = await asyncio.to_thread(
                    mgr.complete_human_takeover,
                    visual_id,
                    takeover_token=raw_takeover_token or None,
                    actor_principal=principal,
                    workspace_id=ws,
                    owner_authenticated=owner_authenticated,
                    note=str(body.get("note") or ""),
                    save_profile=bool(body.get("save_profile", True)),
                    cancel=(op == "cancel"),
                )
                return JSONResponse(res)
            except Exception as exc:
                if isinstance(exc, PermissionError):
                    return JSONResponse({"error": str(exc)}, status_code=401)
                return _map_err(exc)

        return JSONResponse({"error": f"unsupported takeover action: {op!r}"}, status_code=400)

    @router.get("/api/visual-sessions/{visual_id}/audit")
    async def list_visual_session_audit_route(visual_id: str, request: Request, limit: int = 100):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = _caller_tenant(actor)
        st = get_visual_session_store()
        sess = await asyncio.to_thread(st.get_session, visual_id, workspace_id=None if unrestricted else ws)
        if sess is None:
            return JSONResponse({"error": "visual_session_not_found"}, status_code=404)
        entries = await asyncio.to_thread(
            st.list_audit,
            visual_id,
            workspace_id=None if unrestricted else ws,
            limit=limit,
        )
        return JSONResponse({"audit": entries})

    @router.websocket("/api/visual-sessions/{visual_id}/stream")
    async def visual_stream_ws(websocket: WebSocket, visual_id: str):
        authority = (websocket.scope.get("state") or {}).get("authority")
        raw_token = str(
            websocket.headers.get("x-openprogram-takeover-token")
            or websocket.query_params.get("takeover_token")
            or ""
        ).strip()

        mgr = get_visual_session_manager()
        st = get_visual_session_store()
        owner_auth = False
        can_write = False
        is_human_actor = False
        ws_scope: str | None = None
        ws_org: str | None = None
        principal = "human_takeover"
        ws_actor: dict[str, Any] | None = None

        if isinstance(authority, dict) and authority:
            if not _ws_has_any_scope(authority, "sandboxes:manage", "sandboxes:write", "sandboxes:read", "executions:read", "executions:write", "read:*"):
                await websocket.close(code=4403)
                return
            ws, ws_org, unrestricted, principal = _caller_tenant(authority)
            ws_scope = None if unrestricted else ws
            ws_actor = authority
            sess = await asyncio.to_thread(st.get_session, visual_id, workspace_id=ws_scope)
            if sess is None:
                await websocket.close(code=4404)
                return
            owner_auth = unrestricted
            is_human_actor = unrestricted or bool(raw_token)
            can_write = unrestricted or _ws_has_any_scope(
                authority, "sandboxes:manage", "sandboxes:write", "executions:write"
            )
        elif raw_token:
            sess = await asyncio.to_thread(st.verify_takeover_token, visual_id, raw_token)
            if sess is None:
                await websocket.close(code=4401)
                return
            ws_scope = str(sess.get("workspace_id") or "default")
            ws_org = sess.get("org_id")
            can_write = True
            is_human_actor = True
        else:
            await websocket.close(code=4401)
            return

        if sess["status"] == "closed":
            await websocket.close(code=4404)
            return

        if raw_token and not owner_auth:
            try:
                await asyncio.to_thread(
                    mgr.claim_human_takeover,
                    visual_id,
                    takeover_token=raw_token,
                    actor_principal=principal,
                )
            except Exception:
                await websocket.close(code=4401)
                return

        await websocket.accept()
        sub_id, queue = mgr.subscribe_stream(visual_id)
        send_lock = asyncio.Lock()

        async def _ws_send(data: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(data)

        try:
            raw_after = websocket.query_params.get("after_seq")
            ha_enabled = mgr._pub() is not None
            # Sample HA seq cursor BEFORE capture_snapshot so no remote event is skipped in between.
            ha_cursor = await asyncio.to_thread(mgr.current_stream_seq, visual_id) if ha_enabled else 0
            seen_seqs: set[int] = set()

            snap_res = await asyncio.to_thread(
                mgr.capture_snapshot,
                visual_id,
                workspace_id=ws_scope,
                actor="human" if is_human_actor else "agent",
                actor_principal=principal,
            )
            await _ws_send({
                "type": "session.state",
                "session": snap_res["session"],
                "snapshot": snap_res["snapshot"],
            })

            if ha_enabled and raw_after is not None:
                try:
                    start_after = int(raw_after)
                except ValueError:
                    start_after = 0
                replayed = await asyncio.to_thread(
                    mgr.replay_stream_events,
                    visual_id,
                    after_seq=start_after,
                )
                ha_cursor = max(ha_cursor, start_after)
                for item in replayed:
                    seq_val = int(item.get("seq") or 0)
                    if seq_val > ha_cursor:
                        ha_cursor = seq_val
                    if seq_val > 0:
                        if seq_val in seen_seqs:
                            continue
                        seen_seqs.add(seq_val)
                    await _ws_send(item)

            def _push_drop_oldest(item: dict[str, Any]) -> None:
                if queue.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(item)

            async def _sender() -> None:
                while True:
                    event = await queue.get()
                    seq_val = int(event.get("seq") or 0) if isinstance(event, dict) else 0
                    if seq_val > 0:
                        if seq_val in seen_seqs:
                            continue
                        seen_seqs.add(seq_val)
                        if len(seen_seqs) > 1024:
                            cutoff = sorted(seen_seqs)[:512]
                            seen_seqs.difference_update(cutoff)
                    await _ws_send(event)

            async def _ha_tailer() -> None:
                nonlocal ha_cursor
                while True:
                    await asyncio.sleep(0.15)
                    try:
                        next_seq, remote_events = await asyncio.to_thread(
                            mgr.poll_remote_stream_events,
                            visual_id,
                            after_seq=ha_cursor,
                        )
                    except Exception:
                        await asyncio.sleep(0.35)
                        continue
                    if next_seq > ha_cursor:
                        ha_cursor = next_seq
                    for item in remote_events:
                        _push_drop_oldest(item)

            send_task = asyncio.create_task(_sender())
            ha_task = asyncio.create_task(_ha_tailer()) if ha_enabled else None
            try:
                while True:
                    msg = await websocket.receive_json()
                    if not isinstance(msg, dict):
                        continue
                    mtype = str(msg.get("type") or "").strip().lower()
                    if mtype == "ping":
                        await _ws_send({"type": "pong"})
                    elif mtype == "input":
                        if not can_write:
                            await _ws_send({"type": "error", "error": "read_only_connection"})
                            continue
                        act = str(msg.get("action") or "").strip()
                        args = msg.get("args") if isinstance(msg.get("args"), dict) else {}
                        if raw_token and not owner_auth:
                            valid = await asyncio.to_thread(st.verify_takeover_token, visual_id, raw_token)
                            if valid is None:
                                await _ws_send({"type": "error", "error": "takeover_token_expired"})
                                await websocket.close(code=4401)
                                return
                        if ws_actor is not None:
                            abac_err = await _enforce_sandbox_abac(
                                ws_actor,
                                action=f"visual:{act or 'action'}",
                                resource={
                                    "visual_id": visual_id,
                                    "host_kind": sess.get("host_kind"),
                                    "sandbox_id": sess.get("sandbox_id"),
                                    "node_id": sess.get("node_id"),
                                },
                                workspace_id=str(sess.get("workspace_id") or ws_scope or "default"),
                                org_id=ws_org,
                            )
                            if abac_err is not None:
                                await _ws_send({"type": "error", "error": "forbidden_by_abac"})
                                continue
                        try:
                            res = await asyncio.to_thread(
                                mgr.execute_action,
                                visual_id,
                                action=act,
                                args=args,
                                actor="human" if is_human_actor else "agent",
                                actor_principal=principal,
                                workspace_id=ws_scope,
                            )
                            await _ws_send({
                                "type": "input.ack",
                                "action": act,
                                "frame": res["frame"],
                            })
                        except Exception as exc:
                            await _ws_send({"type": "error", "error": str(exc)})
                    elif mtype in {"handback", "complete"}:
                        if not can_write or (not owner_auth and not raw_token):
                            await _ws_send({"type": "error", "error": "read_only_connection"})
                            continue
                        try:
                            done = await asyncio.to_thread(
                                mgr.complete_human_takeover,
                                visual_id,
                                takeover_token=raw_token or None,
                                actor_principal=principal,
                                workspace_id=ws_scope,
                                owner_authenticated=owner_auth,
                                note=str(msg.get("note") or ""),
                                save_profile=bool(msg.get("save_profile", True)),
                            )
                            await _ws_send({"type": "takeover.handback.ack", **done})
                        except Exception as exc:
                            await _ws_send({"type": "error", "error": str(exc)})
            except WebSocketDisconnect:
                pass
            finally:
                send_task.cancel()
                if ha_task is not None:
                    ha_task.cancel()
                with contextlib.suppress(BaseException):
                    await send_task
                if ha_task is not None:
                    with contextlib.suppress(BaseException):
                        await ha_task
        finally:
            mgr.unsubscribe_stream(visual_id, sub_id)

    @router.websocket("/api/visual-sessions/{visual_id}/cdp")
    async def visual_cdp_ws(websocket: WebSocket, visual_id: str):
        authority = (websocket.scope.get("state") or {}).get("authority")
        if not isinstance(authority, dict) or not authority:
            await websocket.close(code=4401)
            return
        if not _ws_has_any_scope(authority, "sandboxes:manage", "sandboxes:write", "executions:write"):
            await websocket.close(code=4403)
            return
        ws, ws_org, unrestricted, principal = _caller_tenant(authority)
        ws_scope = None if unrestricted else ws
        st = get_visual_session_store()
        sess = await asyncio.to_thread(st.get_session, visual_id, workspace_id=ws_scope)
        if sess is None or sess["status"] == "closed":
            await websocket.close(code=4404)
            return
        await websocket.accept()
        mgr = get_visual_session_manager()
        try:
            while True:
                req = await websocket.receive_json()
                if not isinstance(req, dict):
                    continue
                rpc_id = req.get("id")
                method = str(req.get("method") or "").strip()
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                live_sess = await asyncio.to_thread(st.get_session, visual_id, workspace_id=ws_scope)
                if live_sess is None or live_sess["status"] == "closed":
                    await websocket.send_json({"id": rpc_id, "error": {"message": "visual session is closed"}})
                    await websocket.close(code=4404)
                    return
                if not unrestricted and live_sess["status"] in {"awaiting_human", "human_takeover"}:
                    await websocket.send_json(
                        {"id": rpc_id, "error": {"message": "human_takeover_active: CDP paused until human handback"}}
                    )
                    continue
                abac_err = await _enforce_sandbox_abac(
                    authority,
                    action=f"visual:cdp:{method}",
                    resource={
                        "visual_id": visual_id,
                        "host_kind": live_sess.get("host_kind"),
                        "sandbox_id": live_sess.get("sandbox_id"),
                        "node_id": live_sess.get("node_id"),
                        "cdp_method": method,
                    },
                    workspace_id=str(live_sess.get("workspace_id") or ws),
                    org_id=ws_org,
                )
                if abac_err is not None:
                    await websocket.send_json({"id": rpc_id, "error": {"message": "forbidden_by_abac"}})
                    continue
                try:
                    result = await asyncio.to_thread(
                        mgr.execute_cdp,
                        visual_id,
                        method=method,
                        params=params,
                        workspace_id=ws_scope,
                        actor_principal=principal,
                    )
                    await websocket.send_json({"id": rpc_id, "result": result})
                except Exception as exc:
                    await websocket.send_json({"id": rpc_id, "error": {"message": str(exc)}})
        except WebSocketDisconnect:
            pass

    app.include_router(router)


__all__ = ["register"]
