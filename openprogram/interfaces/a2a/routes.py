"""FastAPI HTTP & SSE routes for A2A v0.3/v1.0 & MCP Elicitation management."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from openprogram.interfaces.a2a.executor import get_a2a_service
from openprogram.interfaces.a2a.protocol import build_agent_card, validate_a2a_message
from openprogram.interfaces.mcp_server.oauth21 import (
    build_www_authenticate_header,
    canonical_origin,
)
from openprogram.state.protocols.a2a import get_a2a_store
from openprogram.host._platform.lean_imports import on_use

# Imported where this Worker calls another agent: its transport loads httpx.
_client = on_use("openprogram.interfaces.a2a.client")

_MAX_A2A_BODY_BYTES = 1_048_576  # 1 MiB


def _authorize_route_actor(
    request: Request,
    required_scope: str,
) -> tuple[dict[str, Any] | None, int]:
    """Authenticate caller from ``request.scope['state']['authority']`` without server cycle."""
    from openprogram.runtime.permissions.authority import AuthorityError, owner_authority
    from openprogram.state.authority import (
        SCOPED_SPEAKER_KINDS,
        authority_has_scope,
        normalize_authority,
    )

    state = request.scope.get("state") if isinstance(request.scope, dict) else None
    if not isinstance(state, dict):
        return None, 401
    authority = state.get("authority")
    normalized = normalize_authority(authority)
    if not normalized:
        return None, 401
    principal_id = normalized.get("principal_id")
    if not isinstance(principal_id, str) or not principal_id:
        return None, 401
    if normalized.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        if not authority_has_scope(authority, required_scope):
            return None, 403
        return dict(authority) if isinstance(authority, dict) else normalized, 0
    if normalized.get("authority_tier") != "owner":
        return None, 403
    try:
        canonical = owner_authority(principal_id)
    except AuthorityError:
        return None, 401
    if normalized != canonical:
        return None, 401
    if not authority_has_scope(authority, required_scope):
        return None, 403
    return dict(authority) if isinstance(authority, dict) else normalized, 0


def _authorize_a2a(
    request: Request,
    *,
    required_scope: str = "a2a:read",
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    actor, err = _authorize_route_actor(request, required_scope)
    if err == 403:
        hdr = build_www_authenticate_header(
            canonical_origin(request),
            "/a2a",
            scope=required_scope,
            error="insufficient_scope",
        )
        return None, JSONResponse(
            {"error": "forbidden"},
            status_code=403,
            headers={"WWW-Authenticate": hdr},
        )
    if err == 401 or actor is None:
        hdr = build_www_authenticate_header(
            canonical_origin(request),
            "/a2a",
            scope=required_scope,
            error="invalid_token",
        )
        return None, JSONResponse(
            {"error": "unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": hdr},
        )
    return actor, None


async def _read_json_obj(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > _MAX_A2A_BODY_BYTES:
                return None, JSONResponse({"error": "payload_too_large"}, status_code=413)
        except ValueError:
            pass
    raw = await request.body()
    if len(raw) > _MAX_A2A_BODY_BYTES:
        return None, JSONResponse({"error": "payload_too_large"}, status_code=413)
    try:
        parsed = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(parsed, dict):
        return None, JSONResponse({"error": "JSON payload must be an object"}, status_code=400)
    return parsed, None


def register(app: FastAPI) -> None:
    """Mount A2A discovery, JSON-RPC/SSE, task management & MCP elicitation routes."""
    router = APIRouter(tags=["a2a"])

    @router.get("/.well-known/agent-card.json")
    @router.get("/.well-known/agent.json")
    async def get_public_agent_card(request: Request):
        origin = canonical_origin(request)
        ver = request.headers.get("a2a-version") or request.query_params.get("version")
        return JSONResponse(
            build_agent_card(base_url=origin, extended=False, protocol_version=ver),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/a2a/extended-card")
    async def get_extended_agent_card(request: Request):
        _actor, err_resp = _authorize_a2a(request, required_scope="a2a:read")
        if err_resp is not None:
            return err_resp
        origin = canonical_origin(request)
        ver = request.headers.get("a2a-version") or request.query_params.get("version")
        return JSONResponse(
            build_agent_card(base_url=origin, extended=True, protocol_version=ver),
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/a2a")
    async def post_a2a_rpc(request: Request):
        from openprogram.state.authority import (
            authority_has_scope,
            extract_tenant_context,
            is_scoped_principal,
        )

        # Authenticate bearer/API-key/OAuth principal first (fail-closed)
        actor, err_resp = _authorize_a2a(request, required_scope="a2a:read")
        if err_resp is not None:
            # Allow invoke-only tokens without explicit a2a:read if they hold a2a:invoke
            actor2, err_resp2 = _authorize_a2a(request, required_scope="a2a:invoke")
            if err_resp2 is not None:
                if err_resp2.status_code == 401:
                    hdr = build_www_authenticate_header(
                        canonical_origin(request),
                        "/a2a",
                        scope="a2a:invoke a2a:read",
                        error="invalid_token",
                    )
                    return JSONResponse(
                        {"error": "unauthorized"},
                        status_code=401,
                        headers={"WWW-Authenticate": hdr},
                    )
                return err_resp2
            actor = actor2
        assert actor is not None

        payload, parse_err = await _read_json_obj(request)
        if parse_err is not None:
            return parse_err
        assert payload is not None

        is_owner = not is_scoped_principal(actor)
        ctx = extract_tenant_context(actor)
        ws_id = str(ctx.get("workspace_id") or "default")
        org_id = ctx.get("org_id")
        principal_id = str(ctx.get("principal_id") or "owner/local")
        has_invoke = is_owner or authority_has_scope(actor, "a2a:invoke")
        has_read = is_owner or authority_has_scope(actor, "a2a:read")

        import contextlib
        from openprogram.state.trace_context import (
            bind_trace_context,
            current_traceparent,
            new_child_span,
            parse_traceparent,
        )

        # Fallback if A2A router is mounted without SlowRepliesMiddleware
        with contextlib.ExitStack() as tp_stack:
            if current_traceparent() is None:
                parsed_tp = parse_traceparent(request.headers.get("traceparent"))
                if parsed_tp is not None:
                    tp_stack.enter_context(
                        bind_trace_context(
                            trace_id=parsed_tp[0],
                            span_id=parsed_tp[1],
                            tenant_id=principal_id,
                            workspace_id=ws_id,
                        )
                    )
                    tp_stack.enter_context(new_child_span())
            resp_obj, sse_gen = await get_a2a_service().handle_rpc(
                payload,
                workspace_id=ws_id,
                org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
                principal_id=principal_id,
                caller=actor,
                is_owner=is_owner,
                base_url=canonical_origin(request),
                has_invoke_scope=has_invoke,
                has_read_scope=has_read,
            )
        if sse_gen is not None:
            async def _disconnect_aware_sse():
                try:
                    async for chunk in sse_gen:
                        if await request.is_disconnected():
                            break
                        yield chunk
                finally:
                    aclose = getattr(sse_gen, "aclose", None)
                    if callable(aclose):
                        await aclose()

            return StreamingResponse(
                _disconnect_aware_sse(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache"},
            )
        return JSONResponse(resp_obj or {}, headers={"Cache-Control": "no-store"})

    @router.get("/api/a2a/tasks")
    async def list_a2a_tasks_rest(
        request: Request,
        context_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ):
        from openprogram.state.authority import extract_tenant_context, is_scoped_principal

        actor, err_resp = _authorize_a2a(request, required_scope="a2a:read")
        if err_resp is not None:
            return err_resp
        assert actor is not None
        is_owner = not is_scoped_principal(actor)
        ctx = extract_tenant_context(actor)
        ws_id = None if is_owner else str(ctx.get("workspace_id") or "default")
        org_id = ctx.get("org_id")
        recs = await asyncio.to_thread(
            get_a2a_store().list_tasks,
            workspace_id=ws_id,
            org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
            is_owner=is_owner,
            context_id=context_id,
            state=status,
            limit=limit,
        )
        return JSONResponse({"tasks": [r.to_a2a_task_dict() for r in recs]})

    @router.get("/api/a2a/tasks/{task_id}")
    async def get_a2a_task_rest(task_id: str, request: Request):
        from openprogram.state.authority import extract_tenant_context, is_scoped_principal

        actor, err_resp = _authorize_a2a(request, required_scope="a2a:read")
        if err_resp is not None:
            return err_resp
        assert actor is not None
        is_owner = not is_scoped_principal(actor)
        ctx = extract_tenant_context(actor)
        ws_id = str(ctx.get("workspace_id") or "default")
        org_id = ctx.get("org_id")
        rec, g_err = await asyncio.to_thread(
            get_a2a_store().get_task,
            task_id,
            workspace_id=ws_id,
            org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
            is_owner=is_owner,
        )
        if g_err == 403:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if rec is None:
            return JSONResponse({"error": "task_not_found"}, status_code=404)
        return JSONResponse({"task": rec.to_a2a_task_dict()})

    @router.post("/api/a2a/tasks/{task_id}/cancel")
    async def cancel_a2a_task_rest(task_id: str, request: Request):
        from openprogram.state.authority import extract_tenant_context, is_scoped_principal

        actor, err_resp = _authorize_a2a(request, required_scope="a2a:invoke")
        if err_resp is not None:
            return err_resp
        assert actor is not None
        is_owner = not is_scoped_principal(actor)
        ctx = extract_tenant_context(actor)
        ws_id = str(ctx.get("workspace_id") or "default")
        org_id = ctx.get("org_id")
        rec, c_err = await asyncio.to_thread(
            get_a2a_store().cancel_task,
            task_id,
            workspace_id=ws_id,
            org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
            is_owner=is_owner,
        )
        if c_err == 403:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if c_err == 404:
            return JSONResponse({"error": "task_not_found"}, status_code=404)
        if c_err == 409 or rec is None:
            return JSONResponse({"error": "task_terminal"}, status_code=409)
        get_a2a_service().cancel_and_notify(task_id, context_id=rec.context_id)
        return JSONResponse({"task": rec.to_a2a_task_dict()})

    @router.post("/api/a2a/remote/discover")
    async def discover_remote_a2a(request: Request):
        _actor, err_resp = _authorize_a2a(request, required_scope="a2a:invoke")
        if err_resp is not None:
            return err_resp
        body, parse_err = await _read_json_obj(request)
        if parse_err is not None:
            return parse_err
        assert body is not None
        base_url = str(body.get("base_url") or "").strip()
        try:
            card = await _client.A2AClient().discover_agent_card(base_url, allow_private=False)
            return JSONResponse({"card": card})
        except _client.A2AClientError as exc:
            status = 403 if exc.is_ssrf_blocked else 502
            return JSONResponse({"error": str(exc)}, status_code=status)

    @router.post("/api/a2a/remote/send")
    async def send_remote_a2a(request: Request):
        _actor, err_resp = _authorize_a2a(request, required_scope="a2a:invoke")
        if err_resp is not None:
            return err_resp
        body, parse_err = await _read_json_obj(request)
        if parse_err is not None:
            return parse_err
        assert body is not None
        agent_url = str(body.get("agent_url") or "").strip()
        raw_msg = body.get("message")
        if raw_msg is None and isinstance(body.get("text"), str):
            raw_msg = {"role": "user", "parts": [{"kind": "text", "text": body["text"]}]}
        try:
            clean_msg = validate_a2a_message(raw_msg)
            result = await _client.A2AClient().send_message(
                agent_url,
                clean_msg,
                context_id=str(body["context_id"]) if body.get("context_id") else None,
                task_id=str(body["task_id"]) if body.get("task_id") else None,
                allow_private=False,
            )
            return JSONResponse({"result": result})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except _client.A2AClientError as exc:
            status = 403 if exc.is_ssrf_blocked else 502
            return JSONResponse({"error": str(exc)}, status_code=status)

    def _rpc_error_status(resp_obj: dict[str, Any] | None) -> int:
        if not isinstance(resp_obj, dict) or "error" not in resp_obj:
            return 200
        err = resp_obj.get("error") or {}
        code = int(err.get("code") or -32603) if isinstance(err, dict) else -32603
        if code in (-32001, -32602):
            return 400
        if code == -32003:
            return 403
        if code == -32004:
            return 404
        return 500

    @router.post("/api/a2a/messages")
    async def post_a2a_message_rest(request: Request):
        from openprogram.state.authority import authority_has_scope, extract_tenant_context, is_scoped_principal

        actor, err_resp = _authorize_a2a(request, required_scope="a2a:invoke")
        if err_resp is not None:
            return err_resp
        assert actor is not None
        body, parse_err = await _read_json_obj(request)
        if parse_err is not None:
            return parse_err
        assert body is not None
        is_owner = not is_scoped_principal(actor)
        ctx = extract_tenant_context(actor)
        ws_id = str(ctx.get("workspace_id") or "default")
        org_id = ctx.get("org_id")
        principal_id = str(ctx.get("principal_id") or "owner/local")
        method = "message/stream" if bool(body.get("stream")) else "message/send"
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": "rest-1",
            "method": method,
            "params": {
                "message": body.get("message")
                if isinstance(body.get("message"), dict)
                else {"role": "user", "parts": [{"kind": "text", "text": str(body.get("text") or "")}]},
                **({"metadata": body["metadata"]} if isinstance(body.get("metadata"), dict) else {}),
            },
        }
        has_read = is_owner or authority_has_scope(actor, "a2a:read")
        resp_obj, sse_gen = await get_a2a_service().handle_rpc(
            rpc_payload,
            workspace_id=ws_id,
            org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
            principal_id=principal_id,
            caller=actor,
            is_owner=is_owner,
            base_url=canonical_origin(request),
            has_invoke_scope=True,
            has_read_scope=has_read,
        )
        if sse_gen is not None:
            async def _rest_sse():
                try:
                    async for chunk in sse_gen:
                        if await request.is_disconnected():
                            break
                        yield chunk
                finally:
                    aclose = getattr(sse_gen, "aclose", None)
                    if callable(aclose):
                        await aclose()

            return StreamingResponse(_rest_sse(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
        return JSONResponse(resp_obj or {}, status_code=_rpc_error_status(resp_obj), headers={"Cache-Control": "no-store"})

    @router.post("/api/a2a/tasks/{task_id}/push-config")
    @router.get("/api/a2a/tasks/{task_id}/push-config")
    async def a2a_task_push_config_rest(task_id: str, request: Request):
        from openprogram.state.authority import (
            authority_has_scope,
            extract_tenant_context,
            is_scoped_principal,
        )

        need_scope = "a2a:read" if request.method == "GET" else "a2a:invoke"
        actor, err_resp = _authorize_a2a(request, required_scope=need_scope)
        if err_resp is not None:
            return err_resp
        assert actor is not None
        is_owner = not is_scoped_principal(actor)
        ctx = extract_tenant_context(actor)
        ws_id = str(ctx.get("workspace_id") or "default")
        org_id = ctx.get("org_id")
        principal_id = str(ctx.get("principal_id") or "owner/local")
        has_invoke = is_owner or authority_has_scope(actor, "a2a:invoke")
        has_read = is_owner or authority_has_scope(actor, "a2a:read")
        if request.method == "GET":
            rpc_payload = {"jsonrpc": "2.0", "id": "rest-push", "method": "tasks/pushNotificationConfig/list", "params": {"id": task_id}}
        else:
            body, parse_err = await _read_json_obj(request)
            if parse_err is not None:
                return parse_err
            assert body is not None
            rpc_payload = {
                "jsonrpc": "2.0",
                "id": "rest-push",
                "method": "tasks/pushNotificationConfig/set",
                "params": {"id": task_id, "pushNotificationConfig": body},
            }
        resp_obj, _ = await get_a2a_service().handle_rpc(
            rpc_payload,
            workspace_id=ws_id,
            org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
            principal_id=principal_id,
            caller=actor,
            is_owner=is_owner,
            base_url=canonical_origin(request),
            has_invoke_scope=has_invoke,
            has_read_scope=has_read,
        )
        return JSONResponse(resp_obj or {}, status_code=_rpc_error_status(resp_obj), headers={"Cache-Control": "no-store"})

    @router.get("/api/mcp/elicitations")
    async def list_mcp_elicitations(request: Request):
        from openprogram.extensions.mcp.elicitation import get_elicitation_registry
        from openprogram.state.authority import extract_tenant_context, is_scoped_principal

        actor, err = _authorize_route_actor(request, "mcp:invoke")
        if err == 403:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if err == 401 or actor is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        is_owner = not is_scoped_principal(actor)
        ws_id = None if is_owner else str(extract_tenant_context(actor).get("workspace_id") or "default")
        items = get_elicitation_registry().list_pending(workspace_id=ws_id)
        return JSONResponse({"elicitations": items})

    @router.post("/api/mcp/elicitations/{elicitation_id}/respond")
    async def respond_mcp_elicitation(elicitation_id: str, request: Request):
        from openprogram.extensions.mcp.elicitation import get_elicitation_registry
        from openprogram.state.authority import extract_tenant_context, is_scoped_principal

        actor, err = _authorize_route_actor(request, "mcp:invoke")
        if err == 403:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if err == 401 or actor is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        body, parse_err = await _read_json_obj(request)
        if parse_err is not None:
            return parse_err
        assert body is not None
        is_owner = not is_scoped_principal(actor)
        ws_id = str(extract_tenant_context(actor).get("workspace_id") or "default")
        rec, status_code, err_msg = get_elicitation_registry().resolve(
            elicitation_id,
            str(body.get("action") or ""),
            content=body.get("content") if isinstance(body.get("content"), dict) else None,
            workspace_id=ws_id,
            is_owner=is_owner,
        )
        if status_code != 200 or rec is None:
            return JSONResponse({"error": err_msg or "elicitation_resolve_failed"}, status_code=status_code)
        return JSONResponse({"ok": True, "elicitation": rec.to_public_dict()})

    app.include_router(router)


__all__ = ["register"]
