"""REST endpoints for pending approval waits, escalation decisions, and HMAC callbacks."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import Both, said
from openprogram.interfaces.server.rbac import authorize_route_actor


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _wait_allowed_for_actor(
    wait: Any,
    actor: dict[str, Any] | None,
    bound_session: str | None,
    store: Any,
) -> bool:
    execution = store.get_execution(wait.execution_id)
    if bound_session is not None and (execution is None or execution.session_id != bound_session):
        return False
    if not _is_scoped(actor):
        return True
    assert actor is not None
    actor_ws = actor.get("workspace_id")
    if not isinstance(actor_ws, str) or not actor_ws:
        return False
    req_ws = wait.request.get("workspace_id") if isinstance(wait.request, dict) else None
    if isinstance(req_ws, str) and req_ws:
        return req_ws == actor_ws
    if execution is not None:
        from openprogram.runtime.execution.projections.public import project_id_for_session

        exec_ws = project_id_for_session(execution.session_id)
        return exec_ws == actor_ws
    return False


def _cluster_wait_allowed_for_actor(
    meta: dict[str, Any],
    actor: dict[str, Any] | None,
    bound_session: str | None,
) -> bool:
    if bound_session is not None and str(meta.get("session_id") or "") != bound_session:
        return False
    if not _is_scoped(actor):
        return True
    assert actor is not None
    actor_ws = actor.get("workspace_id")
    if not isinstance(actor_ws, str) or not actor_ws:
        return False
    req = meta.get("request") if isinstance(meta.get("request"), dict) else {}
    c_ws = str(meta.get("workspace_id") or req.get("workspace_id") or "")
    return bool(c_ws) and c_ws == actor_ws


def _authorize_any(request: Request, *scopes: str) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
    last_code = 403
    for scope in scopes:
        actor, bound_session, err_code = authorize_route_actor(request, scope)
        if err_code == 0 and actor is not None:
            return actor, bound_session, None
        if err_code == 401:
            return None, None, JSONResponse({"error": "unauthorized"}, status_code=401)
        last_code = err_code
    return None, None, JSONResponse({"error": "forbidden"}, status_code=last_code)


def register(app) -> None:
    @app.get("/api/approvals/pending")
    async def list_pending_approvals(
        request: Request,
        session_id: str | None = None,
        execution_id: str | None = None,
        include_all: bool = False,
    ):
        actor, bound_session, err = _authorize_any(request, "approvals:read", "executions:read")
        if err is not None:
            return err

        def _load() -> list[dict[str, Any]]:
            from openprogram.runtime.execution import default_store
            from openprogram.runtime.execution.waits import DurableWaitStore, shown_request
            from openprogram.runtime.permissions.approvals.escalation import (
                get_approval_escalation_router,
            )

            store = default_store()
            eff_session = bound_session or session_id
            if bound_session is not None and session_id is not None and session_id != bound_session:
                return []
            waits = DurableWaitStore(store).list_open(session_id=eff_session, execution_id=execution_id)
            router = get_approval_escalation_router()
            items: list[dict[str, Any]] = []
            for wait in waits:
                if wait.kind == "system_access":
                    continue
                if not include_all and wait.kind != "approval":
                    continue
                if not _wait_allowed_for_actor(wait, actor, bound_session, store):
                    continue
                esc = router.get_escalation(wait.wait_id)
                items.append({
                    "wait_id": wait.wait_id,
                    "execution_id": wait.execution_id,
                    "kind": wait.kind,
                    "status": wait.status.value,
                    "claim_generation": wait.claim_generation,
                    "expires_at": wait.expires_at,
                    "created_at": wait.created_at,
                    "request": shown_request(wait.kind, wait.request),
                    "escalation": esc,
                })
            if not _is_scoped(actor):
                from openprogram.interfaces.server.remote_machines.mesh_bridge import active_mesh_store

                if active_mesh_store() is not None:
                    from openprogram.operations.mesh.approval_bridge import get_mesh_approval_bridge
                    from openprogram.operations.mesh.coordinator import get_mesh_coordinator

                    items.extend(
                        get_mesh_approval_bridge().list_mesh_pending_waits(
                            get_mesh_coordinator(),
                            session_id=eff_session,
                            execution_id=execution_id,
                            include_all=include_all,
                        )
                    )
            from openprogram.state.backend_adapter import distributed_coordination_enabled

            if distributed_coordination_enabled():
                from openprogram.runtime.execution.store.distributed_wait_bridge import (
                    get_distributed_wait_bridge,
                )

                seen_ids = {str(item.get("wait_id") or "") for item in items}
                for cwait in get_distributed_wait_bridge().list_cluster_open_waits(
                    session_id=eff_session,
                    execution_id=execution_id,
                ):
                    cwid = str(cwait.get("wait_id") or "")
                    if not cwid or cwid in seen_ids:
                        continue
                    ckind = str(cwait.get("kind") or "")
                    if ckind == "system_access":
                        continue
                    if not include_all and ckind != "approval":
                        continue
                    if not _cluster_wait_allowed_for_actor(cwait, actor, bound_session):
                        continue
                    seen_ids.add(cwid)
                    items.append({
                        "wait_id": cwid,
                        "execution_id": str(cwait.get("execution_id") or ""),
                        "kind": ckind,
                        "status": str(cwait.get("status") or "open"),
                        "claim_generation": int(cwait.get("claim_generation") or 0),
                        "expires_at": float(cwait.get("expires_at") or 0.0),
                        "created_at": float(cwait.get("created_at") or 0.0),
                        "request": shown_request(ckind, cwait.get("request") or {}),
                        "escalation": None,
                        "remote_worker_id": str(cwait.get("owner_worker_id") or ""),
                    })
            return items

        approvals = await asyncio.to_thread(_load)
        return JSONResponse({"approvals": approvals})

    @app.post("/api/approvals/{wait_id}/decide")
    async def decide_approval(wait_id: str, request: Request):
        actor, bound_session, err = _authorize_any(request, "approvals:write", "executions:write")
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)

        decision = str(body.get("decision") or "").strip().lower()
        scope = str(body.get("scope") or "once").strip().lower()
        reason = str(body.get("reason") or "")

        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore
        from openprogram.runtime.permissions.approvals.escalation import (
            get_approval_escalation_router,
        )

        def _decide() -> dict[str, Any]:
            store = default_store()
            wait = DurableWaitStore(store).get_wait(wait_id)
            if wait is None:
                raise LookupError(Both(f"wait not found: {wait_id}", f"找不到这个等待：{wait_id}"))
            if not _wait_allowed_for_actor(wait, actor, bound_session, store):
                raise PermissionError("forbidden")
            return get_approval_escalation_router().resolve_durable_wait(
                wait_id,
                decision=decision,
                scope=scope,
                reason=reason,
                actor=actor,
                store=store,
            )

        try:
            result = await asyncio.to_thread(_decide)
        except LookupError as exc:
            from openprogram.state.backend_adapter import distributed_coordination_enabled

            if distributed_coordination_enabled():
                from openprogram.runtime.execution.store.distributed_wait_bridge import (
                    get_distributed_wait_bridge,
                )

                bridge = get_distributed_wait_bridge()
                cwait = await asyncio.to_thread(bridge.get_cluster_wait, wait_id)
                if cwait is not None:
                    if not _cluster_wait_allowed_for_actor(cwait, actor, bound_session):
                        return JSONResponse({"error": "forbidden"}, status_code=403)
                    owner_worker = str(cwait.get("owner_worker_id") or "")
                    if owner_worker and owner_worker != bridge.worker_id:
                        try:
                            cluster_res = await asyncio.to_thread(
                                bridge.forward_wait_resolution,
                                wait_id,
                                action="decide",
                                payload={
                                    "decision": decision,
                                    "scope": scope,
                                    "reason": reason,
                                },
                                actor=actor,
                                bound_session=bound_session,
                            )
                            return JSONResponse(cluster_res)
                        except LookupError:
                            pass
                        except PermissionError as cexc:
                            return JSONResponse({"error": str(cexc) or "forbidden"}, status_code=403)
                        except ConnectionError as cexc:
                            return JSONResponse({"error": str(cexc)}, status_code=502)
                        except ValueError as cexc:
                            msg = str(cexc)
                            code = 409 if ("duplicate_quorum_voter" in msg or "already terminal" in msg) else 400
                            return JSONResponse({"error": msg}, status_code=code)
                        except Exception as cexc:
                            return JSONResponse({"error": str(cexc)}, status_code=409)
            if not _is_scoped(actor):
                from openprogram.interfaces.server.remote_machines.mesh_bridge import active_mesh_store

                if await asyncio.to_thread(active_mesh_store) is not None:
                    from openprogram.operations.mesh.approval_bridge import get_mesh_approval_bridge
                    from openprogram.operations.mesh.coordinator import get_mesh_coordinator

                    try:
                        remote_res = await get_mesh_approval_bridge().resolve_remote_wait(
                            get_mesh_coordinator(),
                            wait_id,
                            decision=decision,
                            reason=reason,
                            scope=scope,
                            actor_principal=str((actor or {}).get("principal_id") or "") or None,
                            answer=body.get("answer"),
                        )
                        return JSONResponse(remote_res)
                    except LookupError:
                        pass
                    except PermissionError as rexc:
                        return JSONResponse({"error": str(rexc) or "forbidden"}, status_code=403)
                    except ConnectionError as rexc:
                        return JSONResponse({"error": str(rexc)}, status_code=502)
            return JSONResponse({"error": said(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc) or "forbidden"}, status_code=403)
        except ValueError as exc:
            msg = str(exc)
            code = 409 if ("duplicate_quorum_voter" in msg or "already terminal" in msg) else 400
            return JSONResponse({"error": msg}, status_code=code)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse(result)

    @app.post("/api/approvals/{wait_id}/tokens")
    async def issue_callback_tokens(wait_id: str, request: Request):
        actor, bound_session, err = _authorize_any(request, "approvals:write", "executions:write")
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            scope = str(body.get("scope") or "once")
            raw_ttl = body.get("ttl_seconds", 600.0)
            if isinstance(raw_ttl, bool):
                raise ValueError("ttl_seconds must be a positive number")
            ttl_seconds = float(raw_ttl if raw_ttl is not None else 600.0)
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid ttl_seconds"}, status_code=400)
        actor_hint = str((actor or {}).get("principal_id") or "callback")

        def _issue() -> dict[str, Any]:
            from openprogram.runtime.execution import default_store
            from openprogram.runtime.execution.waits import DurableWaitStore
            from openprogram.runtime.permissions.approvals.escalation import (
                get_approval_escalation_router,
            )

            store = default_store()
            wait = DurableWaitStore(store).get_wait(wait_id)
            if wait is None:
                raise LookupError(Both(f"wait not found: {wait_id}", f"找不到这个等待：{wait_id}"))
            if not _wait_allowed_for_actor(wait, actor, bound_session, store):
                raise PermissionError("forbidden")
            router = get_approval_escalation_router()
            approve_tok = router.issue_signed_token(
                wait_id, "approve", scope=scope, actor_hint=actor_hint, ttl_seconds=ttl_seconds
            )
            deny_tok = router.issue_signed_token(
                wait_id, "deny", scope="once", actor_hint=actor_hint, ttl_seconds=ttl_seconds
            )
            return {
                "wait_id": wait_id,
                "approve_token": approve_tok,
                "deny_token": deny_tok,
                "approve_url": f"/api/approvals/callback/{approve_tok}",
                "deny_url": f"/api/approvals/callback/{deny_tok}",
            }

        try:
            payload = await asyncio.to_thread(_issue)
        except PermissionError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        except LookupError as exc:
            return JSONResponse({"error": said(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(payload)

    @app.api_route("/api/approvals/callback/{signed_token}", methods=["GET", "POST"])
    async def approval_callback(signed_token: str, request: Request, confirm: int = 0):
        # Guard against GET link-unfurlers (Slack/email previews) burning single-use tokens:
        # bare GET returns a non-consuming confirmation prompt unless ?confirm=1 is passed.
        if request.method == "GET" and int(confirm) != 1:
            return JSONResponse({
                "ok": False,
                "confirm_required": True,
                "hint": "POST to this URL or pass ?confirm=1 to apply the approval decision.",
            })

        from openprogram.runtime.permissions.approvals.escalation import (
            get_approval_escalation_router,
        )

        router = get_approval_escalation_router()

        def _consume_and_resolve() -> dict[str, Any]:
            claims = router.verify_and_consume_token(signed_token)
            actor = {
                "kind": "callback",
                "id": f"callback:{claims['actor_hint']}",
                "principal_id": claims["actor_hint"],
            }
            res = router.resolve_durable_wait(
                claims["wait_id"],
                decision=claims["decision"],
                scope=claims["scope"],
                actor=actor,
            )
            return {"ok": True, **res}

        try:
            out = await asyncio.to_thread(_consume_and_resolve)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc) or "forbidden"}, status_code=403)
        except ValueError as exc:
            code = str(exc)
            if code in {"invalid_signature", "unknown_token"}:
                return JSONResponse({"error": code}, status_code=401)
            if code == "token_expired":
                return JSONResponse({"error": code}, status_code=410)
            if code == "token_already_used" or "duplicate_quorum_voter" in code or "already terminal" in code:
                return JSONResponse({"error": code}, status_code=409)
            return JSONResponse({"error": code}, status_code=400)
        except LookupError as exc:
            return JSONResponse({"error": said(exc)}, status_code=404)
        return JSONResponse(out)


__all__ = ["register"]
