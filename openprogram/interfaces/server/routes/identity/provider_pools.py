"""Multi-tenant BYOK upstream provider pool management and health probe endpoints."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openprogram.host.security.url_policy import URLPolicyError, URLTrustClass, evaluate_url
from openprogram.interfaces.server.rbac import authorize_route_actor

_log = logging.getLogger(__name__)
_MAX_POOL_BODY_BYTES = 64 * 1024


class ProviderDeploymentCreateRequest(BaseModel):
    scope_type: str = Field(default="workspace")
    scope_id: str
    provider: str
    secret_name: str | None = None
    api_key: str | None = None
    deployment_id: str | None = None
    label: str = ""
    base_url: str = ""
    region: str = ""
    model_alias: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    weight: int = 100
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    billing_mode: str = "byok"
    markup_bps: int = 0
    priority: int = 100
    enabled: bool = True


class ProviderDeploymentUpdateRequest(BaseModel):
    provider: str | None = None
    secret_name: str | None = None
    api_key: str | None = None
    label: str | None = None
    base_url: str | None = None
    region: str | None = None
    model_alias: str | None = None
    headers: dict[str, str] | None = None
    weight: int | None = None
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    billing_mode: str | None = None
    markup_bps: int | None = None
    priority: int | None = None
    enabled: bool | None = None


class ProviderPoolPolicyRequest(BaseModel):
    scope_type: str = Field(default="workspace")
    scope_id: str
    provider: str = "*"
    byok_only: bool = False


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def _is_scoped_actor(actor: dict[str, Any] | None) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if not isinstance(actor, dict):
        return False
    scopes = actor.get("scopes")
    return actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS or (
        isinstance(scopes, (list, tuple, set, frozenset)) and "*" not in scopes
    )


def _scope_access_allowed(actor: dict[str, Any] | None, scope_type: str, scope_id: str) -> bool:
    if not _is_scoped_actor(actor):
        return True
    assert isinstance(actor, dict)
    st = str(scope_type or "").strip().lower()
    sid = str(scope_id or "").strip()
    actor_ws = actor.get("workspace_id") if isinstance(actor.get("workspace_id"), str) and actor.get("workspace_id") else None
    actor_org = actor.get("org_id") if isinstance(actor.get("org_id"), str) and actor.get("org_id") else None
    if actor_ws is not None:
        return st == "workspace" and sid == actor_ws
    if actor_org is not None:
        if st == "org":
            return sid == actor_org
        if st == "workspace":
            from openprogram.state.org_hierarchy import workspace_belongs_to_org

            return workspace_belongs_to_org(sid, actor_org)
        return False
    return False


def _validate_pool_base_url(base_url: str | None) -> str:
    url = str(base_url or "").strip()
    if not url:
        return ""
    decision = evaluate_url(
        "tenant_provider_pool",
        "POST",
        url,
        trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
        allowed_schemes=frozenset({"https"}),
        allowed_methods=frozenset({"POST"}),
        proxy_resolves=False,
    )
    return decision.normalized_url


async def _read_json_body(request: Request, model_cls: type[BaseModel]) -> tuple[BaseModel | None, JSONResponse | None]:
    raw = await request.body()
    if len(raw) > _MAX_POOL_BODY_BYTES:
        return None, JSONResponse({"error": "request body too large"}, status_code=413)
    try:
        parsed = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(parsed, dict):
        return None, JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    try:
        return model_cls.model_validate(parsed), None
    except Exception as exc:
        return None, JSONResponse({"error": str(exc)}, status_code=400)


router = APIRouter()


@router.post("/api/identity/provider-pools", openapi_extra=_openapi_body(ProviderDeploymentCreateRequest))
async def api_create_provider_pool_deployment(request: Request):
    req_model, err = await _read_json_body(request, ProviderDeploymentCreateRequest)
    if err is not None:
        return err
    assert isinstance(req_model, ProviderDeploymentCreateRequest)

    st = req_model.scope_type.strip().lower()
    sid = req_model.scope_id.strip()
    ws_param = sid if st == "workspace" else None
    actor, _, err_code = authorize_route_actor(request, "secrets:write", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_scope_access_allowed, actor, st, sid):
        return JSONResponse({"error": "forbidden"}, status_code=403)

    scoped = _is_scoped_actor(actor)
    bmode = str(req_model.billing_mode or "byok").strip().lower()
    if scoped:
        if bmode != "byok" or int(req_model.markup_bps or 0) != 0:
            return JSONResponse({"error": "forbidden"}, status_code=403)
    if not (req_model.api_key or req_model.secret_name):
        return JSONResponse({"error": "either api_key or secret_name is required"}, status_code=400)
    if scoped and req_model.secret_name and not str(req_model.secret_name).strip().startswith("byok_"):
        return JSONResponse({"error": "scoped tenant deployments may only bind byok_ secrets"}, status_code=403)
    dep_id_req = str(req_model.deployment_id or "").strip()
    sname_req = str(req_model.secret_name or "").strip()
    if dep_id_req.lower().startswith("mesh_inf_") or sname_req.upper().startswith("MESH_INF_TOK_"):
        return JSONResponse({"error": "reserved mesh inference identifier"}, status_code=403)

    try:
        clean_url = await asyncio.to_thread(_validate_pool_base_url, req_model.base_url)
    except URLPolicyError as exc:
        return JSONResponse({"error": f"base_url rejected by URL policy: {exc}"}, status_code=403)

    from openprogram.state.provider_pools import get_tenant_provider_pool_store
    from openprogram.state.secrets.vault import get_secret_vault

    def _create() -> dict[str, Any]:
        store = get_tenant_provider_pool_store()
        if req_model.deployment_id:
            existing_dep = store.get_deployment(str(req_model.deployment_id).strip())
            if existing_dep is not None and (existing_dep.scope_type != st or existing_dep.scope_id != sid):
                raise PermissionError("forbidden")
        prov = req_model.provider.strip().lower()
        sname = (req_model.secret_name or "").strip()
        vault = get_secret_vault()
        created_fresh_secret = False
        if req_model.api_key:
            if not sname:
                sname = f"byok_{prov}_{uuid.uuid4().hex[:10]}"
                created_fresh_secret = True
            vault.set_secret(
                st,
                sid,
                sname,
                req_model.api_key,
                description=f"BYOK upstream key for {prov}",
            )
        else:
            existing_secret = vault.get_secret_value(st, sid, sname)
            if existing_secret is None:
                raise ValueError(f"secret {sname!r} not found in {st}:{sid}")

        try:
            dep = store.upsert_deployment(
                deployment_id=req_model.deployment_id,
                scope_type=st,
                scope_id=sid,
                provider=prov,
                secret_name=sname,
                label=req_model.label,
                base_url=clean_url,
                region=req_model.region,
                model_alias=req_model.model_alias,
                headers=req_model.headers,
                weight=req_model.weight,
                rpm_limit=req_model.rpm_limit,
                tpm_limit=req_model.tpm_limit,
                billing_mode=bmode,
                markup_bps=req_model.markup_bps,
                priority=req_model.priority,
                enabled=req_model.enabled,
            )
        except Exception:
            if created_fresh_secret:
                try:
                    vault.delete_secret(st, sid, sname)
                except Exception:
                    _log.debug("failed cleaning up orphaned BYOK secret %s", sname, exc_info=True)
            raise
        return dep.to_dict()

    try:
        dep_dict = await asyncio.to_thread(_create)
    except PermissionError:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    except ValueError as exc:
        msg = "invalid deployment specification" if "another scope" in str(exc) else str(exc)
        return JSONResponse({"error": msg}, status_code=400)
    return JSONResponse({"ok": True, "deployment": dep_dict}, status_code=201)


@router.get("/api/identity/provider-pools")
async def api_list_provider_pools(request: Request):
    raw_st = request.query_params.get("scope_type")
    scope_type = raw_st.strip().lower() if raw_st is not None and raw_st.strip() else None
    scope_id = request.query_params.get("scope_id")
    if scope_id is not None:
        scope_id = scope_id.strip() or None
    provider = request.query_params.get("provider")
    ws_param = scope_id if scope_type == "workspace" and scope_id else None
    actor, _, err_code = authorize_route_actor(request, "secrets:read", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    scoped = _is_scoped_actor(actor)
    if scoped:
        if scope_type is not None or scope_id is not None:
            if not scope_type or not scope_id or not await asyncio.to_thread(_scope_access_allowed, actor, scope_type, scope_id):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        else:
            assert isinstance(actor, dict)
            actor_ws = actor.get("workspace_id") if isinstance(actor.get("workspace_id"), str) and actor.get("workspace_id") else None
            actor_org = actor.get("org_id") if isinstance(actor.get("org_id"), str) and actor.get("org_id") else None
            if actor_ws:
                scope_type, scope_id = "workspace", actor_ws
            elif actor_org:
                scope_type, scope_id = "org", actor_org
            else:
                return JSONResponse({"error": "forbidden"}, status_code=403)

    from openprogram.state.provider_pools import get_tenant_provider_pool_store

    def _list() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        store = get_tenant_provider_pool_store()
        deps = store.list_deployments(
            scope_type=scope_type,
            scope_id=scope_id,
            provider=provider,
        )
        pols = store.list_policies(scope_type=scope_type, scope_id=scope_id)
        if scoped and scope_type == "org" and scope_id:
            from openprogram.state.org_hierarchy import get_org_hierarchy_store

            org_ws_ids = {
                w.workspace_id
                for w in get_org_hierarchy_store().list_workspaces(org_id=scope_id)
                if w.workspace_id
            }
            if org_ws_ids:
                all_deps = store.list_deployments(scope_type="workspace", provider=provider)
                for wd in all_deps:
                    if wd.scope_id in org_ws_ids:
                        deps.append(wd)
                all_pols = store.list_policies(scope_type="workspace")
                for wp in all_pols:
                    if wp.scope_id in org_ws_ids:
                        pols.append(wp)
        return [d.to_dict() for d in deps], [p.to_dict() for p in pols]

    try:
        dep_list, pol_list = await asyncio.to_thread(_list)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "deployments": dep_list, "policies": pol_list})


@router.patch("/api/identity/provider-pools/{deployment_id}", openapi_extra=_openapi_body(ProviderDeploymentUpdateRequest))
async def api_update_provider_pool_deployment(deployment_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "secrets:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    req_model, err = await _read_json_body(request, ProviderDeploymentUpdateRequest)
    if err is not None:
        return err
    assert isinstance(req_model, ProviderDeploymentUpdateRequest)

    from openprogram.state.provider_pools import get_tenant_provider_pool_store
    from openprogram.state.secrets.vault import get_secret_vault

    existing = await asyncio.to_thread(get_tenant_provider_pool_store().get_deployment, deployment_id)
    if existing is None:
        return JSONResponse({"error": "not found"}, status_code=404)

    ws_param = existing.scope_id if existing.scope_type == "workspace" else None
    actor, _, err_code = authorize_route_actor(request, "secrets:write", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_scope_access_allowed, actor, existing.scope_type, existing.scope_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)

    updates = req_model.model_dump(exclude_unset=True)
    scoped = _is_scoped_actor(actor)
    if scoped:
        if "billing_mode" in updates and str(updates["billing_mode"] or "").strip().lower() != "byok":
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if "markup_bps" in updates and int(updates["markup_bps"] or 0) != int(existing.markup_bps):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if "secret_name" in updates and updates["secret_name"] is not None:
            if not str(updates["secret_name"]).strip().startswith("byok_"):
                return JSONResponse({"error": "scoped tenant deployments may only bind byok_ secrets"}, status_code=403)

    if "base_url" in updates and updates["base_url"] is not None:
        try:
            updates["base_url"] = await asyncio.to_thread(_validate_pool_base_url, updates["base_url"])
        except URLPolicyError as exc:
            return JSONResponse({"error": f"base_url rejected by URL policy: {exc}"}, status_code=403)

    new_key = updates.pop("api_key", None)
    if "base_url" in updates and updates["base_url"] is not None:
        if str(updates["base_url"] or "") != str(existing.base_url or "") and not new_key:
            return JSONResponse({"error": "changing base_url requires re-supplying api_key"}, status_code=400)

    def _update() -> dict[str, Any] | None:
        vault = get_secret_vault()
        if new_key:
            sname = str(updates.get("secret_name") or existing.secret_name).strip()
            vault.set_secret(
                existing.scope_type,
                existing.scope_id,
                sname,
                new_key,
                description=f"Rotated BYOK key for {updates.get('provider') or existing.provider}",
            )
            updates["secret_name"] = sname
        elif "secret_name" in updates and updates["secret_name"] is not None:
            if vault.get_secret_value(existing.scope_type, existing.scope_id, str(updates["secret_name"])) is None:
                raise ValueError(f"secret {updates['secret_name']!r} not found in {existing.scope_type}:{existing.scope_id}")
        updated = get_tenant_provider_pool_store().update_deployment(deployment_id, **updates)
        return updated.to_dict() if updated is not None else None

    try:
        dep_dict = await asyncio.to_thread(_update)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if dep_dict is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "deployment": dep_dict})


@router.delete("/api/identity/provider-pools/{deployment_id}")
async def api_delete_provider_pool_deployment(deployment_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "secrets:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    from openprogram.state.provider_pools import get_tenant_provider_pool_store
    from openprogram.state.secrets.vault import get_secret_vault

    existing = await asyncio.to_thread(get_tenant_provider_pool_store().get_deployment, deployment_id)
    if existing is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    ws_param = existing.scope_id if existing.scope_type == "workspace" else None
    actor, _, err_code = authorize_route_actor(request, "secrets:write", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_scope_access_allowed, actor, existing.scope_type, existing.scope_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)

    delete_secret = request.query_params.get("delete_secret", "").strip().lower() in {"1", "true", "yes"}

    def _delete() -> bool:
        removed = get_tenant_provider_pool_store().delete_deployment(deployment_id)
        if removed and delete_secret:
            get_secret_vault().delete_secret(
                existing.secret_scope_type,
                existing.secret_scope_id,
                existing.secret_name,
            )
        return removed

    removed = await asyncio.to_thread(_delete)
    if not removed:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "deleted": deployment_id})


@router.put("/api/identity/provider-pools/policy", openapi_extra=_openapi_body(ProviderPoolPolicyRequest))
async def api_set_provider_pool_policy(request: Request):
    req_model, err = await _read_json_body(request, ProviderPoolPolicyRequest)
    if err is not None:
        return err
    assert isinstance(req_model, ProviderPoolPolicyRequest)

    ws_param = req_model.scope_id if req_model.scope_type.strip().lower() == "workspace" else None
    actor, _, err_code = authorize_route_actor(request, "secrets:write", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_scope_access_allowed, actor, req_model.scope_type, req_model.scope_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)

    from openprogram.state.provider_pools import get_tenant_provider_pool_store

    try:
        pol = await asyncio.to_thread(
            get_tenant_provider_pool_store().set_policy,
            req_model.scope_type,
            req_model.scope_id,
            req_model.provider,
            byok_only=req_model.byok_only,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "policy": pol.to_dict()})


@router.post("/api/identity/provider-pools/{deployment_id}/test")
async def api_test_provider_pool_deployment(deployment_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "secrets:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    from openprogram.models.auth.tenant_resolver import get_deployment_rate_tracker
    from openprogram.state.provider_pools import get_tenant_provider_pool_store
    from openprogram.state.secrets.vault import get_secret_vault

    dep = await asyncio.to_thread(get_tenant_provider_pool_store().get_deployment, deployment_id)
    if dep is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    ws_param = dep.scope_id if dep.scope_type == "workspace" else None
    actor, _, err_code = authorize_route_actor(request, "secrets:write", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_scope_access_allowed, actor, dep.scope_type, dep.scope_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)

    def _probe() -> dict[str, Any]:
        secret_ok = False
        try:
            val = get_secret_vault().get_secret_value(dep.secret_scope_type, dep.secret_scope_id, dep.secret_name)
            secret_ok = bool(val)
        except Exception:
            secret_ok = False
        url_ok = True
        url_error = None
        if dep.base_url:
            try:
                _validate_pool_base_url(dep.base_url)
            except URLPolicyError as exc:
                url_ok = False
                url_error = str(exc)
        rate_snap = get_deployment_rate_tracker().snapshot(dep.deployment_id)
        return {
            "ok": bool(dep.enabled and secret_ok and url_ok and not rate_snap["in_cooldown"]),
            "deployment_id": dep.deployment_id,
            "provider": dep.provider,
            "enabled": dep.enabled,
            "secret_readable": secret_ok,
            "url_valid": url_ok,
            "url_error": url_error,
            "billing_mode": dep.billing_mode,
            **rate_snap,
        }

    result = await asyncio.to_thread(_probe)
    return JSONResponse(result)


def register(app) -> None:
    app.include_router(router)
