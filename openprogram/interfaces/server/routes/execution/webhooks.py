"""Outbound webhook and declarative inbound trigger REST routes."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.runtime.events.triggers import InboundTriggerRouter, get_trigger_store
from openprogram.runtime.events.webhooks import WebhookDispatcher, get_webhook_store


class WebhookCreateRequest(BaseModel):
    url: str
    event_types: list[str] = Field(default_factory=lambda: ["*"])
    workspace_id: str = "default"
    secret: str | None = None


class TriggerCreateRequest(BaseModel):
    name: str = ""
    source: str = "github"
    event_type: str = "*"
    workflow_name: str = ""
    workspace_id: str = "default"
    filter_expr: dict[str, Any] = Field(default_factory=dict)
    secret: str | None = None
    target_type: str = "workflow"
    target_config: dict[str, Any] = Field(default_factory=dict)


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


_MAX_TRIGGER_BODY_BYTES = 64 * 1024
_MAX_TRIGGER_CONFIG_BODY_BYTES = 256 * 1024


def _scoped_workspace(actor: dict[str, Any] | None) -> str | None:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if not isinstance(actor, dict):
        return None
    if actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS:
        return None
    if "*" in (actor.get("scopes") or ()):
        return None
    ws = actor.get("workspace_id")
    return str(ws) if isinstance(ws, str) and ws else None


def _is_scoped_actor(actor: dict[str, Any] | None) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _actor_can_access_trigger_ws(actor: dict[str, Any] | None, target_ws: str) -> bool:
    if not _is_scoped_actor(actor):
        return True
    assert actor is not None
    actor_ws = actor.get("workspace_id")
    actor_org = actor.get("org_id")
    if isinstance(actor_ws, str) and actor_ws:
        return target_ws == actor_ws
    if isinstance(actor_org, str) and actor_org:
        from openprogram.state.org_hierarchy import workspace_belongs_to_org

        return workspace_belongs_to_org(target_ws, actor_org)
    return False


def register(app) -> None:
    """Register outbound ``/api/webhooks*``, inbound ``/api/triggers*``, and ``/hooks/triggers/*``."""
    router = APIRouter()

    @router.post("/api/webhooks", openapi_extra=_openapi_body(WebhookCreateRequest))
    async def api_create_webhook(request: Request):
        try:
            raw = await request.body()
            body = json.loads(raw) if raw and raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            ws = str(body.get("workspace_id") or "default").strip() or "default"
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        _, _, err_code = authorize_route_actor(request, "webhooks:write", workspace_id=ws)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        try:
            sub, raw_secret = await asyncio.to_thread(
                get_webhook_store().create_subscription,
                str(body.get("url") or ""),
                event_types=body.get("event_types"),
                workspace_id=ws,
                secret=body.get("secret"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "webhook": asdict(sub), "secret": raw_secret}, status_code=201)

    @router.get("/api/webhooks")
    async def api_list_webhooks(request: Request, workspace_id: str | None = None):
        actor, _, err_code = authorize_route_actor(request, "webhooks:read", workspace_id=workspace_id)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        actor_ws = actor.get("workspace_id") if isinstance(actor, dict) else None
        effective_ws = workspace_id or (str(actor_ws) if isinstance(actor_ws, str) and actor_ws else None)
        subs = await asyncio.to_thread(get_webhook_store().list_subscriptions, workspace_id=effective_ws)
        return JSONResponse({"webhooks": [asdict(s) for s in subs]})

    @router.delete("/api/webhooks/{webhook_id}")
    async def api_delete_webhook(webhook_id: str, request: Request):
        actor, _, err_code = authorize_route_actor(request, "webhooks:write")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        store = get_webhook_store()
        actor_ws = _scoped_workspace(actor)
        if actor_ws is not None:
            found = await asyncio.to_thread(store.get_subscription_with_secret, webhook_id)
            if found is None:
                return JSONResponse({"error": "not_found", "webhook_id": webhook_id}, status_code=404)
            if found[0].workspace_id != actor_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        deleted = await asyncio.to_thread(store.delete_subscription, webhook_id)
        if not deleted:
            return JSONResponse({"error": "not_found", "webhook_id": webhook_id}, status_code=404)
        return JSONResponse({"ok": True, "webhook_id": webhook_id})

    @router.get("/api/webhooks/dlq")
    async def api_list_webhook_dlq(request: Request, limit: int = 100):
        actor, _, err_code = authorize_route_actor(request, "webhooks:read")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        store = get_webhook_store()
        actor_ws = _scoped_workspace(actor)
        rows = await asyncio.to_thread(
            store.list_dlq,
            limit=max(1, min(int(limit), 500)),
        )
        if actor_ws is not None:
            allowed_wids = {s.webhook_id for s in await asyncio.to_thread(store.list_subscriptions, workspace_id=actor_ws)}
            rows = [r for r in rows if r.webhook_id in allowed_wids]
        return JSONResponse({"dlq": [asdict(r) for r in rows]})

    @router.post("/api/webhooks/dlq/{delivery_id}/replay")
    async def api_replay_webhook_dlq(delivery_id: str, request: Request):
        actor, _, err_code = authorize_route_actor(request, "webhooks:write")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        store = get_webhook_store()
        actor_ws = _scoped_workspace(actor)
        if actor_ws is not None:
            delivery_rec = await asyncio.to_thread(store.get_delivery, delivery_id)
            if delivery_rec is None:
                return JSONResponse({"error": f"unknown delivery: {delivery_id}"}, status_code=404)
            found = await asyncio.to_thread(store.get_subscription_with_secret, delivery_rec.webhook_id)
            if found is not None and found[0].workspace_id != actor_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        dispatcher = WebhookDispatcher(store)
        try:
            delivery = await asyncio.to_thread(dispatcher.replay_dlq, delivery_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse({"ok": True, "delivery": asdict(delivery)})

    @router.post("/api/triggers", openapi_extra=_openapi_body(TriggerCreateRequest))
    async def api_create_trigger(request: Request):
        try:
            raw = await request.body()
            if len(raw) > _MAX_TRIGGER_CONFIG_BODY_BYTES:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body = json.loads(raw) if raw and raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            ws = str(body.get("workspace_id") or "default").strip() or "default"
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        actor, _, err_code = authorize_route_actor(request, "triggers:write", workspace_id=ws)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        target_type = str(body.get("target_type") or "workflow").strip().lower()
        target_cfg = body.get("target_config") if isinstance(body.get("target_config"), dict) else {}
        if target_type == "swarm":
            _ta, _, team_err = authorize_route_actor(request, "team:write", workspace_id=ws)
            if team_err:
                return JSONResponse({"error": "forbidden"}, status_code=team_err)
            from openprogram.state.abac_policy import get_abac_policy_engine

            abac = get_abac_policy_engine()
            try:
                if await asyncio.to_thread(abac.has_active_policies):
                    org_id = actor.get("org_id") if isinstance(actor, dict) else None
                    dec = await asyncio.to_thread(
                        abac.evaluate,
                        actor=actor if isinstance(actor, dict) else {"workspace_id": ws},
                        action="swarm:create",
                        resource={"project_id": target_cfg.get("project_id"), "source": "trigger"},
                        workspace_id=ws,
                        org_id=org_id if isinstance(org_id, str) else None,
                    )
                    if dec.effect in {"deny", "require_approval"}:
                        return JSONResponse({"error": "abac_policy_denied", "reason": dec.reason}, status_code=403)
            except Exception:
                return JSONResponse({"error": "abac_policy_unavailable"}, status_code=503)
        try:
            rule, raw_secret = await asyncio.to_thread(
                get_trigger_store().create_rule,
                name=str(body.get("name") or ""),
                source=str(body.get("source") or "openprogram"),
                event_type=str(body.get("event_type") or "*"),
                workflow_name=str(body.get("workflow_name") or ""),
                workspace_id=ws,
                filter_expr=body.get("filter_expr") if isinstance(body.get("filter_expr"), dict) else None,
                secret=body.get("secret"),
                target_type=target_type,
                target_config=target_cfg,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "trigger": asdict(rule), "secret": raw_secret}, status_code=201)

    @router.get("/api/triggers")
    async def api_list_triggers(request: Request, workspace_id: str | None = None):
        actor, _, err_code = authorize_route_actor(request, "triggers:read", workspace_id=workspace_id)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        actor_ws = _scoped_workspace(actor)
        effective_ws = actor_ws if actor_ws is not None else workspace_id
        rules = await asyncio.to_thread(get_trigger_store().list_rules, workspace_id=effective_ws)
        if _is_scoped_actor(actor):
            rules = await asyncio.to_thread(
                lambda: [r for r in rules if _actor_can_access_trigger_ws(actor, r.workspace_id)]
            )
        return JSONResponse({"triggers": [asdict(r) for r in rules]})

    @router.delete("/api/triggers/{trigger_id}")
    async def api_delete_trigger(trigger_id: str, request: Request):
        actor, _, err_code = authorize_route_actor(request, "triggers:write")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        t_store = get_trigger_store()
        if _is_scoped_actor(actor):
            found = await asyncio.to_thread(t_store.get_rule_with_secret, trigger_id)
            if found is None:
                return JSONResponse({"error": "not_found", "trigger_id": trigger_id}, status_code=404)
            if not await asyncio.to_thread(_actor_can_access_trigger_ws, actor, found[0].workspace_id):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        deleted = await asyncio.to_thread(t_store.delete_rule, trigger_id)
        if not deleted:
            return JSONResponse({"error": "not_found", "trigger_id": trigger_id}, status_code=404)
        return JSONResponse({"ok": True, "trigger_id": trigger_id})

    @router.post("/hooks/triggers/{trigger_id}")
    async def hook_receive_trigger(trigger_id: str, request: Request):
        from openprogram.runtime.execution.workflow_engine import get_workflow_engine

        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > _MAX_TRIGGER_BODY_BYTES:
                return JSONResponse({"error": "payload_too_large"}, status_code=413)
            chunks.append(chunk)
        body = b"".join(chunks)
        headers = {k.lower(): v for k, v in request.headers.items()}
        router_svc = InboundTriggerRouter(get_trigger_store())
        try:
            res = await router_svc.verify_and_dispatch(
                trigger_id,
                headers=headers,
                body=body,
                engine=get_workflow_engine(),
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)
        return JSONResponse({"ok": True, **asdict(res)})

    @router.get("/api/triggers/dlq")
    async def api_list_trigger_dlq(
        request: Request,
        workspace_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ):
        actor, _, err_code = authorize_route_actor(request, "triggers:read", workspace_id=workspace_id)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        if workspace_id is not None and not await asyncio.to_thread(
            _actor_can_access_trigger_ws, actor, workspace_id
        ):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        actor_ws = _scoped_workspace(actor)
        effective_ws = actor_ws if actor_ws is not None else workspace_id
        rows = await asyncio.to_thread(
            get_trigger_store().list_dlq,
            workspace_id=effective_ws,
            status=status,
            limit=limit,
        )
        if _is_scoped_actor(actor):
            rows = await asyncio.to_thread(
                lambda: [r for r in rows if _actor_can_access_trigger_ws(actor, r.workspace_id)]
            )
        return JSONResponse({"dlq": [asdict(r) for r in rows]})

    @router.post("/api/triggers/dlq/{dlq_id}/replay")
    async def api_replay_trigger_dlq(dlq_id: str, request: Request):
        from openprogram.runtime.execution.workflow_engine import get_workflow_engine

        actor, _, err_code = authorize_route_actor(request, "triggers:write")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        t_store = get_trigger_store()
        item = await asyncio.to_thread(t_store.get_dlq, dlq_id)
        if item is None:
            return JSONResponse({"error": "not_found", "dlq_id": dlq_id}, status_code=404)
        if not await asyncio.to_thread(_actor_can_access_trigger_ws, actor, item.workspace_id):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        router_svc = InboundTriggerRouter(t_store)
        try:
            res = await router_svc.replay_dlq(dlq_id, engine=get_workflow_engine())
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except Exception as exc:
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        from openprogram.state.audit_chain import get_audit_chain_store

        await asyncio.to_thread(
            get_audit_chain_store().append,
            category="triggers",
            action="trigger.dlq.replayed",
            outcome="success",
            actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
            workspace_id=item.workspace_id,
            resource=dlq_id,
            metadata={"execution_id": res.execution_id, "target_type": res.target_type},
        )
        return JSONResponse({"ok": True, **asdict(res)})

    app.include_router(router)


__all__ = ["register"]
