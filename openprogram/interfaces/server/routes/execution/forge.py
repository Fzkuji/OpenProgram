"""REST routes for GitHub App, GitLab & Linear Forge Plane integrations & Live PR Watchdog."""
from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.operations.forge.common import scrub_forge_text
from openprogram.operations.forge_plane import get_forge_control_plane
from openprogram.state.audit_chain import get_audit_chain_store
from openprogram.state.authority import SCOPED_SPEAKER_KINDS
from openprogram.state.forge_connections import get_forge_connection_store
from openprogram.state.secrets.vault import get_secret_vault

_MAX_FORGE_BODY_BYTES = 256 * 1024


def _safe_error_msg(exc: BaseException, workspace_id: str = "default") -> str:
    return scrub_forge_text(str(exc), workspace_id=workspace_id, max_chars=512)


def _caller_tenant(actor: dict[str, Any] | None) -> tuple[str, str | None, bool]:
    if not isinstance(actor, dict):
        return "default", None, True
    ws = str(actor.get("workspace_id") or "default").strip() or "default"
    org = str(actor.get("org_id")).strip() if isinstance(actor.get("org_id"), str) and actor.get("org_id").strip() else None
    unrestricted = actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS or "*" in (actor.get("scopes") or ())
    return ws, org, unrestricted


def _authorize_any(request: Request, *scopes: str) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    last_code = 403
    for scope in scopes:
        actor, _session, err_code = authorize_route_actor(request, scope)
        if err_code == 0 and actor is not None:
            return actor, None
        if err_code == 401:
            last_code = 401
    return None, JSONResponse({"error": "unauthorized" if last_code == 401 else "forbidden"}, status_code=last_code)


async def _raw_bounded_body(request: Request) -> tuple[bytes | None, JSONResponse | None]:
    raw_cl = request.headers.get("content-length")
    if raw_cl and raw_cl.strip().isdigit() and int(raw_cl.strip()) > _MAX_FORGE_BODY_BYTES:
        return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > _MAX_FORGE_BODY_BYTES:
            return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
        buf.extend(chunk)
    return bytes(buf), None


async def _json_obj(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw, berr = await _raw_bounded_body(request)
    if berr is not None:
        return None, berr
    assert raw is not None
    if not raw or not raw.strip():
        return {}, None
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(obj, dict):
        return None, JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    return obj, None


def _resolve_target_ws(body: dict[str, Any], actor_ws: str, unrestricted: bool) -> tuple[str | None, JSONResponse | None]:
    req_ws = body.get("workspace_id")
    if isinstance(req_ws, str) and req_ws.strip():
        clean = req_ws.strip()
        if not unrestricted and clean != actor_ws:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return clean, None
    return actor_ws, None


def register(app) -> None:
    """Mount Wave 22C Forge Plane REST & signed webhook endpoints."""
    router = APIRouter(tags=["execution"])

    @router.post("/api/forge/installations")
    async def register_forge_installation_route(request: Request):
        actor, err = _authorize_any(request, "workflows:run", "executions:write", "sandboxes:manage")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        eff_ws, ws_err = _resolve_target_ws(body, ws, unrestricted)
        if ws_err is not None:
            return ws_err
        assert eff_ws is not None

        inst_id = f"fi_{secrets.token_hex(8)}"
        secret_ref = str(body.get("secret_ref_id") or "").strip()
        wh_ref = str(body.get("webhook_secret_ref_id") or "").strip()
        raw_secret = body.get("secret_value")
        raw_wh_secret = body.get("webhook_secret")

        def _create():
            vault = get_secret_vault()
            eff_secret_ref = secret_ref
            eff_wh_ref = wh_ref
            if isinstance(raw_secret, str) and raw_secret:
                eff_secret_ref = eff_secret_ref or f"forge_{inst_id}_cred"
                vault.set_secret("workspace", eff_ws, eff_secret_ref, raw_secret, description="Forge API credential")
            if isinstance(raw_wh_secret, str) and raw_wh_secret:
                eff_wh_ref = eff_wh_ref or f"forge_{inst_id}_wh"
                vault.set_secret("workspace", eff_ws, eff_wh_ref, raw_wh_secret, description="Forge webhook secret")
            inst = get_forge_connection_store().create_installation(
                installation_id=inst_id,
                workspace_id=eff_ws,
                org_id=org,
                provider=str(body.get("provider") or ""),
                external_account=str(body.get("external_account") or ""),
                api_base_url=str(body.get("api_base_url") or ""),
                secret_ref_id=eff_secret_ref,
                webhook_secret_ref_id=eff_wh_ref,
                repo_allowlist=body.get("repo_allowlist") or (),
                policy=body.get("policy") if isinstance(body.get("policy"), dict) else None,
            )
            get_audit_chain_store().append(
                category="forge",
                action="forge.installation.created",
                outcome="success",
                actor_principal=str((actor or {}).get("principal_id") or "owner"),
                workspace_id=eff_ws,
                resource=inst_id,
                metadata={"provider": inst["provider"], "external_account": inst["external_account"]},
            )
            return inst

        try:
            inst = await asyncio.to_thread(_create)
            return JSONResponse({"installation": inst})
        except ValueError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=400)

    @router.get("/api/forge/installations")
    async def list_forge_installations_route(request: Request, provider: str | None = None, limit: int = 50):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        rows = await asyncio.to_thread(
            get_forge_connection_store().list_installations,
            workspace_id=None if unrestricted else ws,
            provider=provider,
            limit=limit,
        )
        return JSONResponse({"installations": rows})

    @router.delete("/api/forge/installations/{installation_id}")
    async def delete_forge_installation_route(installation_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "sandboxes:manage")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        deleted = await asyncio.to_thread(
            get_forge_connection_store().delete_installation,
            installation_id,
            workspace_id=None if unrestricted else ws,
        )
        if not deleted:
            return JSONResponse({"error": "forge_installation_not_found"}, status_code=404)
        return JSONResponse({"deleted": True, "installation_id": installation_id})

    @router.post("/api/forge/webhooks/{provider}")
    async def forge_webhook_route(
        provider: str,
        request: Request,
        installation_id: str | None = None,
        async_mode: bool | None = Query(default=None, alias="async"),
    ):
        raw, berr = await _raw_bounded_body(request)
        if berr is not None:
            return berr
        assert raw is not None
        headers = {k: v for k, v in request.headers.items()}
        try:
            res = await asyncio.to_thread(
                get_forge_control_plane().handle_webhook,
                provider,
                headers,
                raw,
                installation_id=installation_id,
                async_mode=async_mode,
            )
            code = 202 if res.get("queued") else 200
            return JSONResponse(res, status_code=code)
        except PermissionError as exc:
            msg = _safe_error_msg(exc)
            code = 403 if "allowlist" in msg.lower() else 401
            return JSONResponse({"error": msg}, status_code=code)
        except ValueError as exc:
            return JSONResponse({"error": _safe_error_msg(exc)}, status_code=400)

    @router.get("/api/forge/webhooks/jobs")
    async def list_forge_webhook_jobs_route(
        request: Request,
        status: str | None = None,
        limit: int = 50,
    ):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            rows = await asyncio.to_thread(
                get_forge_connection_store().list_webhook_jobs,
                workspace_id=None if unrestricted else ws,
                status=status,
                limit=limit,
            )
            return JSONResponse({"jobs": rows})
        except ValueError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, ws)}, status_code=400)

    @router.get("/api/forge/webhooks/jobs/{job_id}")
    async def get_forge_webhook_job_route(job_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        job = await asyncio.to_thread(
            get_forge_connection_store().get_webhook_job,
            job_id,
            workspace_id=None if unrestricted else ws,
        )
        if job is None:
            return JSONResponse({"error": "forge_webhook_job_not_found"}, status_code=404)
        return JSONResponse({"job": job})

    @router.post("/api/forge/pr/publish")
    async def publish_pr_route(request: Request):
        actor, err = _authorize_any(request, "executions:write", "workflows:run", "sandboxes:manage")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        eff_ws, ws_err = _resolve_target_ws(body, ws, unrestricted)
        if ws_err is not None:
            return ws_err
        assert eff_ws is not None

        try:
            res = await asyncio.to_thread(
                get_forge_control_plane().publish_pr,
                workspace_id=eff_ws,
                org_id=org,
                installation_id=str(body.get("installation_id") or ""),
                repo_full_name=str(body.get("repo_full_name") or ""),
                repo_path=str(body.get("repo_path") or ""),
                branch=str(body.get("branch") or ""),
                base_branch=str(body.get("base_branch") or "main"),
                title=str(body.get("title") or ""),
                body=str(body.get("body") or ""),
                commit_message=str(body.get("commit_message") or ""),
                auto_commit=bool(body.get("auto_commit", True)),
                attach_watchdog=bool(body.get("attach_watchdog", True)),
                auto_push=bool(body.get("auto_push", True)),
                preview_url=str(body.get("preview_url") or ""),
                parent_binding_id=body.get("parent_binding_id"),
                sandbox_id=body.get("sandbox_id"),
                session_id=body.get("session_id"),
                is_scoped=not unrestricted,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=403)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=400)

    @router.post("/api/forge/pr/attach")
    async def attach_pr_watchdog_route(request: Request):
        actor, err = _authorize_any(request, "executions:write", "sandboxes:manage")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        eff_ws, ws_err = _resolve_target_ws(body, ws, unrestricted)
        if ws_err is not None:
            return ws_err
        assert eff_ws is not None

        pr_num = body.get("pr_number")
        if isinstance(pr_num, bool) or not isinstance(pr_num, int) or pr_num <= 0:
            return JSONResponse({"error": "pr_number must be a positive integer"}, status_code=400)
        try:
            res = await asyncio.to_thread(
                get_forge_control_plane().attach_pr_watchdog,
                workspace_id=eff_ws,
                org_id=org,
                installation_id=str(body.get("installation_id") or ""),
                repo_full_name=str(body.get("repo_full_name") or ""),
                pr_number=pr_num,
                branch=str(body.get("branch") or ""),
                base_branch=str(body.get("base_branch") or "main"),
                head_sha=str(body.get("head_sha") or ""),
                repo_path=str(body.get("repo_path") or ""),
                sandbox_id=body.get("sandbox_id"),
                session_id=body.get("session_id"),
                preview_url=str(body.get("preview_url") or ""),
                parent_binding_id=body.get("parent_binding_id"),
                max_repair_attempts=int(body.get("max_repair_attempts", 3)),
                max_cost_usd=float(body.get("max_cost_usd", 5.0)),
                auto_heal_ci=bool(body.get("auto_heal_ci", True)),
                is_scoped=not unrestricted,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=400)

    @router.get("/api/forge/pr/bindings")
    async def list_pr_bindings_route(
        request: Request,
        installation_id: str | None = None,
        status: str | None = None,
        parent_binding_id: str | None = None,
        limit: int = 50,
    ):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        rows = await asyncio.to_thread(
            get_forge_connection_store().list_pr_bindings,
            workspace_id=None if unrestricted else ws,
            installation_id=installation_id,
            status=status,
            parent_binding_id=parent_binding_id,
            limit=limit,
        )
        return JSONResponse({"bindings": rows})

    @router.post("/api/forge/pr/{binding_id}/heal")
    async def heal_pr_binding_route(binding_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "workflows:run", "sandboxes:manage")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        try:
            res = await asyncio.to_thread(
                get_forge_control_plane().heal_binding,
                binding_id,
                workspace_id=None if unrestricted else ws,
                post_comment=bool(body.get("post_comment", True)),
                update_check_run=bool(body.get("update_check_run", True)),
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, ws)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, ws)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, ws)}, status_code=400)

    @router.post("/api/forge/pr/{binding_id}/rebase-stack")
    async def rebase_pr_stack_route(binding_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "sandboxes:manage")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            res = await asyncio.to_thread(
                get_forge_control_plane().rebase_stack,
                binding_id,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, ws)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, ws)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, ws)}, status_code=400)

    @router.post("/api/forge/linear/{installation_id}/issues/{issue_id}/sync")
    async def sync_linear_issue_route(installation_id: str, issue_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        eff_ws, ws_err = _resolve_target_ws(body, ws, unrestricted)
        if ws_err is not None:
            return ws_err
        assert eff_ws is not None
        try:
            res = await asyncio.to_thread(
                get_forge_control_plane().sync_linear_issue_run,
                installation_id,
                issue_id,
                workspace_id=eff_ws,
                prompt=str(body.get("prompt") or ""),
                preview_url=str(body.get("preview_url") or ""),
                update_state_id=body.get("update_state_id"),
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": _safe_error_msg(exc, eff_ws)}, status_code=400)

    app.include_router(router)


__all__ = ["register"]
