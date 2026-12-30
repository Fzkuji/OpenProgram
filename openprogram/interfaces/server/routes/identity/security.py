"""REST control-plane endpoints for Dataflow-Taint Firewall & MCP Supply-Chain Pinning.

A handler without a body is a plain function, which the framework runs in a
thread. One with a body authenticates, reads it and hands the rest to a thread.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor, require_owner_route
from openprogram.state.authority import SCOPED_SPEAKER_KINDS
from openprogram.state.safeguards.mcp_supply_chain import get_mcp_supply_chain_store
from openprogram.state.org_hierarchy import workspace_belongs_to_org
from openprogram.state.safeguards.taint_ledger import TaintSinkPolicy, get_taint_ledger

router = APIRouter()


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _resolve_workspace(actor: dict[str, Any] | None, requested_ws: str | None) -> tuple[str | None, bool]:
    """Return ``(effective_workspace_id, allowed)`` honoring tenant isolation for scoped actors."""
    eff_ws = str(requested_ws or "").strip() or str((actor or {}).get("workspace_id") or "").strip() or "default"
    if not _is_scoped(actor):
        return eff_ws, True
    actor_ws = (actor or {}).get("workspace_id")
    actor_org = (actor or {}).get("org_id")
    if isinstance(actor_ws, str) and actor_ws:
        return (eff_ws, actor_ws == eff_ws)
    if isinstance(actor_org, str) and actor_org:
        return (eff_ws, workspace_belongs_to_org(eff_ws, actor_org))
    return (None, False)


def _resolve_scope(
    scope_type: str,
    scope_id: str,
    actor: dict[str, Any] | None,
) -> tuple[str | None, str | None, bool]:
    """Return ``(org_id, workspace_id, allowed)`` for scoped taint policy reads/writes."""
    st = str(scope_type or "workspace").strip().lower()
    sid = str(scope_id or "").strip()
    if st not in {"global", "org", "workspace"}:
        return None, None, False
    if st == "workspace":
        eff_ws, ok = _resolve_workspace(actor, sid or None)
        return None, eff_ws, ok
    if st == "org":
        if not sid:
            sid = str((actor or {}).get("org_id") or "").strip()
        if not sid:
            return None, None, False
        if _is_scoped(actor):
            actor_org = (actor or {}).get("org_id")
            actor_ws = (actor or {}).get("workspace_id")
            if not (isinstance(actor_org, str) and actor_org == sid and not actor_ws):
                return sid, None, False
        return sid, None, True
    if _is_scoped(actor):
        return None, None, False
    return None, None, True


def _actor_principal(actor: dict[str, Any] | None) -> str:
    if isinstance(actor, dict):
        return str(actor.get("principal_id") or actor.get("display_name") or "operator")
    return "operator"


# -- Dataflow-Taint Firewall Endpoints ----------------------------------------


@router.get("/api/security/taint/sessions")
def list_taint_sessions(
    request: Request,
    workspace_id: str = "",
    min_tier: str = "",
    limit: int = 100,
):
    req_ws = workspace_id.strip() or None
    actor, _, err = authorize_route_actor(request, "policies:read", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    filter_ws = eff_ws if (_is_scoped(actor) or req_ws is not None) else None
    ledger = get_taint_ledger()
    rows = ledger.list_sessions(
        workspace_id=filter_ws,
        min_tier=min_tier.strip() or None,
        limit=max(1, min(int(limit), 500)),
    )
    return JSONResponse({"sessions": [r.to_dict() for r in rows]})


@router.get("/api/security/taint/sessions/{session_id}")
def get_taint_session(request: Request, session_id: str):
    actor, _, err = authorize_route_actor(request, "policies:read")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    ledger = get_taint_ledger()
    rec = ledger.get_session(session_id)
    if rec is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    _, ok = _resolve_workspace(actor, rec.workspace_id)
    if not ok:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return JSONResponse({"session": rec.to_dict()})


@router.delete("/api/security/taint/sessions/{session_id}")
def clear_taint_session(request: Request, session_id: str):
    actor, _, err = authorize_route_actor(request, "policies:write")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    ledger = get_taint_ledger()
    rec = ledger.get_session(session_id)
    if rec is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    _, ok = _resolve_workspace(actor, rec.workspace_id)
    if not ok:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    from openprogram.runtime.security.taint import clear_session_taint

    clear_session_taint(session_id)
    return JSONResponse({"cleared": True, "session_id": session_id})


@router.get("/api/security/taint/policy")
def get_taint_policy(
    request: Request,
    scope_type: str = "workspace",
    scope_id: str = "",
):
    st = str(scope_type or "workspace").strip().lower()
    sid = scope_id.strip()
    req_ws = sid if st == "workspace" and sid else None
    actor, _, err = authorize_route_actor(request, "policies:read", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    org_id, ws_id, ok = _resolve_scope(st, sid, actor)
    if not ok:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    ledger = get_taint_ledger()
    strict = _is_scoped(actor)
    effective = ledger.get_policy(org_id=org_id, workspace_id=ws_id)
    policies = ledger.list_policies(
        org_id=org_id,
        workspace_id=ws_id,
        strict_scope=strict,
    )
    return JSONResponse({"effective": effective.to_dict(), "policies": policies})


@router.put("/api/security/taint/policy")
async def put_taint_policy(request: Request):
    # Authenticate BEFORE parsing body so unauthenticated callers always receive 401.
    _, _, err_pre = authorize_route_actor(request, "policies:write")
    if err_pre:
        return JSONResponse({"error": "unauthorized" if err_pre == 401 else "forbidden"}, status_code=err_pre)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    return await asyncio.to_thread(_put_taint_policy, request, body)


def _put_taint_policy(request: Request, body: dict[str, Any]) -> JSONResponse:
    scope_type = str(body.get("scope_type") or "workspace").strip().lower()
    scope_id = str(body.get("scope_id") or "").strip()
    req_ws = scope_id if scope_type == "workspace" and scope_id else None
    actor, _, err = authorize_route_actor(request, "policies:write", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    org_id, ws_id, ok = _resolve_scope(scope_type, scope_id, actor)
    if not ok:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    if "policy" in body:
        raw_policy = body["policy"]
        if not isinstance(raw_policy, dict):
            return JSONResponse({"error": "policy must be an object"}, status_code=400)
    else:
        raw_policy = body
    try:
        policy = TaintSinkPolicy.from_dict(raw_policy)
    except Exception as exc:
        return JSONResponse({"error": f"invalid taint policy: {exc}"}, status_code=400)

    target_scope_id = ws_id if scope_type == "workspace" else (org_id if scope_type == "org" else "global")
    ledger = get_taint_ledger()
    saved = ledger.set_policy(
        policy,
        scope_type=scope_type,
        scope_id=target_scope_id or "default",
    )
    return JSONResponse({"scope_type": scope_type, "scope_id": target_scope_id or "default", "policy": saved.to_dict()})


# -- MCP Supply-Chain Pinning Endpoints ---------------------------------------


@router.get("/api/mcp/pins")
def list_mcp_pins(
    request: Request,
    server_name: str = "",
    status: str = "",
    workspace_id: str = "",
):
    req_ws = workspace_id.strip() or None
    actor, _, err = authorize_route_actor(request, "policies:read", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    store = get_mcp_supply_chain_store()
    pins = store.list_pins(
        server_name=server_name.strip() or None,
        status=status.strip() or None,
        workspace_id=eff_ws,
    )
    return JSONResponse({"workspace_id": eff_ws, "pins": [p.to_dict() for p in pins]})


@router.get("/api/mcp/pins/drifts")
def list_mcp_pin_drifts(
    request: Request,
    server_name: str = "",
    event_kind: str = "",
    workspace_id: str = "",
    limit: int = 100,
):
    req_ws = workspace_id.strip() or None
    actor, _, err = authorize_route_actor(request, "policies:read", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    store = get_mcp_supply_chain_store()
    drifts = store.list_drifts(
        server_name=server_name.strip() or None,
        event_kind=event_kind.strip() or None,
        workspace_id=eff_ws,
        limit=max(1, min(int(limit), 500)),
    )
    return JSONResponse({"workspace_id": eff_ws, "drifts": [d.to_dict() for d in drifts]})


@router.get("/api/mcp/pins/policy")
def get_mcp_pin_policy(request: Request, workspace_id: str = ""):
    req_ws = workspace_id.strip() or None
    actor, _, err = authorize_route_actor(request, "policies:read", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    store = get_mcp_supply_chain_store()
    pol = store.get_policy(eff_ws)
    return JSONResponse({"policy": pol.to_dict()})


@router.put("/api/mcp/pins/policy")
async def put_mcp_pin_policy(request: Request):
    _, _, err_pre = authorize_route_actor(request, "mcp:manage")
    if err_pre:
        return JSONResponse({"error": "unauthorized" if err_pre == 401 else "forbidden"}, status_code=err_pre)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    return await asyncio.to_thread(_put_mcp_pin_policy, request, body)


def _put_mcp_pin_policy(request: Request, body: dict[str, Any]) -> JSONResponse:
    req_ws = str(body.get("workspace_id") or "").strip() or None
    actor, _, err = authorize_route_actor(request, "mcp:manage", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    store = get_mcp_supply_chain_store()
    try:
        saved = store.set_policy(
            mode=str(body.get("mode") or "tofu"),
            block_poisoned_descriptions=bool(body.get("block_poisoned_descriptions", True)),
            quarantine_on_drift=bool(body.get("quarantine_on_drift", True)),
            workspace_id=eff_ws,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"policy": saved.to_dict()})


@router.post("/api/mcp/pins/{server}/{tool}/approve")
async def approve_mcp_pin(request: Request, server: str, tool: str):
    _, _, err_pre = authorize_route_actor(request, "mcp:manage")
    if err_pre:
        return JSONResponse({"error": "unauthorized" if err_pre == 401 else "forbidden"}, status_code=err_pre)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    return await asyncio.to_thread(_approve_mcp_pin, request, server, tool, body)


def _approve_mcp_pin(request: Request, server: str, tool: str, body: dict[str, Any]) -> JSONResponse:
    req_ws = str(body.get("workspace_id") or "").strip() or None
    actor, _, err = authorize_route_actor(request, "mcp:manage", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    expected_sha256 = str(body.get("expected_sha256") or "").strip() or None
    ack_poison = bool(body.get("acknowledge_poisoning", False))
    store = get_mcp_supply_chain_store()
    try:
        pin = store.approve_tool(
            server,
            tool,
            approved_by=_actor_principal(actor),
            expected_sha256=expected_sha256,
            acknowledge_poisoning=ack_poison,
            workspace_id=eff_ws,
        )
    except KeyError:
        return JSONResponse({"error": "pin_not_found"}, status_code=404)
    except PermissionError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    # Only unscoped global operators mutate shared process-global tool registry;
    # workspace-scoped approvals are enforced per-workspace at permission_decision time.
    if not _is_scoped(actor):
        from openprogram.extensions.mcp.registry import resync_server_tools
        registered = resync_server_tools(server)
    else:
        registered = []
    return JSONResponse({"pin": pin.to_dict(), "registered_tools": registered})


@router.post("/api/mcp/pins/{server}/{tool}/quarantine")
async def quarantine_mcp_pin(request: Request, server: str, tool: str):
    _, _, err_pre = authorize_route_actor(request, "mcp:manage")
    if err_pre:
        return JSONResponse({"error": "unauthorized" if err_pre == 401 else "forbidden"}, status_code=err_pre)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    return await asyncio.to_thread(_quarantine_mcp_pin, request, server, tool, body)


def _quarantine_mcp_pin(request: Request, server: str, tool: str, body: dict[str, Any]) -> JSONResponse:
    req_ws = str(body.get("workspace_id") or "").strip() or None
    actor, _, err = authorize_route_actor(request, "mcp:manage", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    reason = str(body.get("reason") or "quarantined by operator").strip()
    store = get_mcp_supply_chain_store()
    try:
        pin = store.quarantine_tool(
            server,
            tool,
            reason=reason,
            actor=_actor_principal(actor),
            workspace_id=eff_ws,
        )
    except KeyError:
        return JSONResponse({"error": "pin_not_found"}, status_code=404)
    if not _is_scoped(actor):
        from openprogram.extensions.mcp.registry import resync_server_tools
        registered = resync_server_tools(server)
    else:
        registered = []
    return JSONResponse({"pin": pin.to_dict(), "registered_tools": registered})


# -- Interactive Permission & Hook Dry-Run Inspector Endpoints ----------------


def _parse_inspector_args_json(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    if raw is None or raw == "":
        return {}, None
    if isinstance(raw, dict):
        return dict(raw), None
    if isinstance(raw, str):
        import json

        try:
            parsed = json.loads(raw)
        except ValueError:
            return None, "args must be valid JSON"
        if not isinstance(parsed, dict):
            return None, "args must be a JSON object"
        return parsed, None
    return None, "args must be a JSON object"


def _explain_permissions_sync(
    *,
    tool: str,
    args: dict[str, Any],
    session_id: str | None,
    permission_mode: str | None,
    cwd: str | None,
    rules: Any = None,
    authority: dict[str, Any] | None = None,
) -> JSONResponse:
    from openprogram.runtime.permissions.inspector import explain_permission_decision

    try:
        report = explain_permission_decision(
            tool,
            args,
            session_id=session_id,
            permission_mode=permission_mode,
            cwd=cwd,
            rules=rules,
            authority=authority,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(report)


@router.get("/api/permissions/explain")
def explain_permissions_get(
    request: Request,
    tool: str = "",
    args: str = "{}",
    session_id: str = "",
    permission_mode: str = "",
    cwd: str = "",
):
    actor, auth_err = require_owner_route(request, "policies:read")
    if auth_err is not None:
        return auth_err
    clean_tool = tool.strip()
    if not clean_tool:
        return JSONResponse({"error": "tool is required"}, status_code=400)
    parsed_args, args_err = _parse_inspector_args_json(args)
    if args_err is not None or parsed_args is None:
        return JSONResponse({"error": args_err or "invalid args"}, status_code=400)
    return _explain_permissions_sync(
        tool=clean_tool,
        args=parsed_args,
        session_id=session_id.strip() or None,
        permission_mode=permission_mode.strip() or None,
        cwd=cwd.strip() or None,
        authority=actor,
    )


@router.post("/api/permissions/explain")
async def explain_permissions_post(request: Request):
    actor, auth_err = require_owner_route(request, "policies:read")
    if auth_err is not None:
        return auth_err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    clean_tool = str(body.get("tool") or body.get("tool_name") or "").strip()
    if not clean_tool:
        return JSONResponse({"error": "tool is required"}, status_code=400)
    parsed_args, args_err = _parse_inspector_args_json(body.get("args"))
    if args_err is not None or parsed_args is None:
        return JSONResponse({"error": args_err or "invalid args"}, status_code=400)
    raw_rules = body.get("rules")
    if raw_rules is not None and not isinstance(raw_rules, dict):
        return JSONResponse({"error": "rules must be a JSON object"}, status_code=400)
    return await asyncio.to_thread(
        _explain_permissions_sync,
        tool=clean_tool,
        args=parsed_args,
        session_id=str(body.get("session_id") or "").strip() or None,
        permission_mode=str(body.get("permission_mode") or "").strip() or None,
        cwd=str(body.get("cwd") or "").strip() or None,
        rules=raw_rules,
        authority=actor,
    )


def _test_hooks_sync(body: dict[str, Any]) -> JSONResponse:
    from openprogram.runtime.events.hook_tester import dry_run_hooks

    event_name = str(body.get("event") or body.get("event_name") or "").strip()
    if not event_name:
        return JSONResponse({"error": "event is required"}, status_code=400)
    tool_name = str(body.get("tool") or body.get("tool_name") or "").strip()
    parsed_args, args_err = _parse_inspector_args_json(body.get("args"))
    if args_err is not None or parsed_args is None:
        return JSONResponse({"error": args_err or "invalid args"}, status_code=400)
    payload_overrides = body.get("payload")
    if payload_overrides is not None and not isinstance(payload_overrides, dict):
        return JSONResponse({"error": "payload must be a JSON object"}, status_code=400)
    report = dry_run_hooks(
        event_name,
        tool_name=tool_name,
        args=parsed_args,
        cwd=str(body.get("cwd") or "").strip() or None,
        session_id=str(body.get("session_id") or "").strip(),
        execute=bool(body.get("execute") is True),
        payload_overrides=payload_overrides,
    )
    status = 200 if report.get("ok") else 400
    return JSONResponse(report, status_code=status)


@router.post("/api/hooks/test")
async def test_hooks_post(request: Request):
    _, auth_err = require_owner_route(request, "policies:read")
    if auth_err is not None:
        return auth_err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    raw_execute = body.get("execute", False)
    if not isinstance(raw_execute, bool):
        return JSONResponse({"error": "execute must be a boolean"}, status_code=400)
    if raw_execute is True:
        _, write_err = require_owner_route(request, "policies:write")
        if write_err is not None:
            return write_err
    return await asyncio.to_thread(_test_hooks_sync, body)


__all__ = ["router"]
