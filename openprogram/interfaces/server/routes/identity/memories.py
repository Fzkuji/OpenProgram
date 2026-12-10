"""Memory-as-a-Service (MaaS) REST API backed by BiTemporalKnowledgeGraph (`/v1/memories/*`)."""
from __future__ import annotations

import asyncio
import math
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.authority import SCOPED_SPEAKER_KINDS
from openprogram.state.memory.knowledge_graph import get_knowledge_graph
from openprogram.state.org_hierarchy import workspace_belongs_to_org

router = APIRouter()


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _resolve_workspace(actor: dict[str, Any] | None, requested_ws: str | None) -> tuple[str | None, bool]:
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


def _scoped_workspace_filter(actor: dict[str, Any] | None) -> str | None:
    if not _is_scoped(actor):
        return None
    actor_ws = (actor or {}).get("workspace_id")
    if isinstance(actor_ws, str) and actor_ws.strip():
        return actor_ws.strip()
    return None


def _actor_principal(actor: dict[str, Any] | None) -> str:
    if isinstance(actor, dict):
        return str(actor.get("principal_id") or actor.get("display_name") or "operator")
    return "operator"


def _parse_float(raw: Any, *, field_name: str = "value", default: float | None = None) -> float | None:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} cannot be boolean")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a valid number") from exc
    if not math.isfinite(val):
        raise ValueError(f"{field_name} must be finite")
    return val


@router.post("/v1/memories")
async def create_memory(request: Request):
    actor, _, err = authorize_route_actor(request, "memory:write")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)

    req_ws = str(body.get("workspace_id") or "").strip() or None
    if req_ws:
        actor, _, err = authorize_route_actor(request, "memory:write", workspace_id=req_ws)
        if err:
            return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    scope_type = str(body.get("scope_type") or "workspace").strip().lower()
    scoped = _is_scoped(actor)
    if scoped:
        if scope_type == "global":
            return JSONResponse({"error": "forbidden"}, status_code=403)
        actor_ws = (actor or {}).get("workspace_id")
        if scope_type == "org" and isinstance(actor_ws, str) and actor_ws:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        eff_org_id = (actor or {}).get("org_id")
    else:
        eff_org_id = body.get("org_id") or (actor or {}).get("org_id")

    raw_tags = body.get("tags")
    if raw_tags is not None and not isinstance(raw_tags, list):
        return JSONResponse({"error": "tags must be a list"}, status_code=400)
    raw_cites = body.get("citations")
    if raw_cites is not None and not isinstance(raw_cites, list):
        return JSONResponse({"error": "citations must be a list"}, status_code=400)
    raw_meta = body.get("metadata")
    if raw_meta is not None and not isinstance(raw_meta, dict):
        return JSONResponse({"error": "metadata must be an object"}, status_code=400)

    try:
        conf_val = float(_parse_float(body.get("confidence", 1.0), field_name="confidence", default=1.0) or 1.0)
        imp_val = float(_parse_float(body.get("importance", 0.5), field_name="importance", default=0.5) or 0.5)
        valid_val = _parse_float(body.get("valid_at"), field_name="valid_at")
        rec_val = _parse_float(body.get("recorded_at"), field_name="recorded_at")
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    kg = get_knowledge_graph()
    try:
        mem = await asyncio.to_thread(
            kg.add_memory,
            str(body.get("content") or ""),
            memory_id=body.get("memory_id"),
            workspace_id=eff_ws,
            org_id=eff_org_id,
            scope_type=scope_type,
            scope_id=str(body.get("scope_id") or eff_ws),
            user_id=body.get("user_id"),
            agent_id=body.get("agent_id"),
            session_id=body.get("session_id"),
            project_id=body.get("project_id"),
            memory_type=str(body.get("memory_type") or "semantic"),
            summary=str(body.get("summary") or ""),
            tags=list(raw_tags or ()),
            metadata=raw_meta,
            citations=list(raw_cites or ()),
            embedding=body.get("embedding"),
            confidence=conf_val,
            importance=imp_val,
            valid_at=valid_val,
            recorded_at=rec_val,
            supersedes_memory_id=body.get("supersedes_memory_id"),
            triples=body.get("triples"),
            entities=body.get("entities"),
            actor=_actor_principal(actor),
            sync_mesh=bool(body.get("sync_mesh", False)),
        )
        detail = await asyncio.to_thread(kg.get_memory, mem.memory_id, workspace_id=eff_ws)
    except PermissionError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(detail or {"memory": mem.to_dict()}, status_code=201)


@router.get("/v1/memories")
async def list_memories(
    request: Request,
    workspace_id: str = "",
    user_id: str = "",
    agent_id: str = "",
    session_id: str = "",
    project_id: str = "",
    memory_type: str = "",
    include_invalid: bool = False,
    limit: int = 100,
):
    req_ws = workspace_id.strip() or None
    actor, _, err = authorize_route_actor(request, "memory:read", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    kg = get_knowledge_graph()
    items = await asyncio.to_thread(
        kg.list_memories,
        workspace_id=eff_ws,
        user_id=user_id.strip() or None,
        agent_id=agent_id.strip() or None,
        session_id=session_id.strip() or None,
        project_id=project_id.strip() or None,
        memory_type=memory_type.strip() or None,
        include_invalid=bool(include_invalid),
        limit=max(1, min(int(limit), 500)),
    )
    return JSONResponse({"workspace_id": eff_ws, "memories": [m.to_dict() for m in items]})


@router.post("/v1/memories/search")
async def search_memories(request: Request):
    actor, _, err = authorize_route_actor(request, "memory:read")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)

    req_ws = str(body.get("workspace_id") or "").strip() or None
    if req_ws:
        actor, _, err = authorize_route_actor(request, "memory:read", workspace_id=req_ws)
        if err:
            return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    raw_tags = body.get("tags")
    if raw_tags is not None and not isinstance(raw_tags, list):
        return JSONResponse({"error": "tags must be a list"}, status_code=400)
    try:
        val_t = _parse_float(body.get("valid_at"), field_name="valid_at")
        rec_t = _parse_float(body.get("as_of_recorded_at"), field_name="as_of_recorded_at")
        raw_top_k = body.get("top_k", 10)
        raw_hops = body.get("graph_hops", 2)
        if isinstance(raw_top_k, bool) or isinstance(raw_hops, bool):
            raise ValueError("top_k and graph_hops cannot be boolean")
        top_k = max(1, min(int(raw_top_k), 100))
        graph_hops = max(1, min(int(raw_hops), 3))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    kg = get_knowledge_graph()
    hits = await asyncio.to_thread(
        kg.hybrid_search,
        str(body.get("query") or ""),
        workspace_id=eff_ws,
        user_id=body.get("user_id"),
        agent_id=body.get("agent_id"),
        session_id=body.get("session_id"),
        project_id=body.get("project_id"),
        memory_type=body.get("memory_type"),
        tags=raw_tags,
        valid_at=val_t,
        as_of_recorded_at=rec_t,
        include_invalid=bool(body.get("include_invalid", False)),
        top_k=top_k,
        graph_hops=graph_hops,
    )
    return JSONResponse({"workspace_id": eff_ws, "hits": hits})


@router.get("/v1/memories/graph")
async def query_memory_graph(
    request: Request,
    workspace_id: str = "",
    entity: str = "",
    relation: str = "",
    valid_at: str = "",
    as_of_recorded_at: str = "",
    hops: int = 2,
    include_invalid: bool = False,
    limit: int = 200,
):
    req_ws = workspace_id.strip() or None
    actor, _, err = authorize_route_actor(request, "memory:read", workspace_id=req_ws)
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        val_t = _parse_float(valid_at)
        rec_t = _parse_float(as_of_recorded_at)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    kg = get_knowledge_graph()
    graph = await asyncio.to_thread(
        kg.query_graph,
        workspace_id=eff_ws,
        entity=entity.strip() or None,
        relation=relation.strip() or None,
        valid_at=val_t,
        as_of_recorded_at=rec_t,
        hops=max(1, min(int(hops), 3)),
        include_invalid=bool(include_invalid),
        limit=max(1, min(int(limit), 500)),
    )
    return JSONResponse(graph)


@router.post("/v1/memories/consolidate")
async def consolidate_memories(request: Request):
    actor, _, err = authorize_route_actor(request, "memory:write")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    req_ws = str(body.get("workspace_id") or "").strip() or None
    if req_ws:
        actor, _, err = authorize_route_actor(request, "memory:write", workspace_id=req_ws)
        if err:
            return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        thresh = float(_parse_float(body.get("similarity_threshold", 0.88), field_name="similarity_threshold", default=0.88) or 0.88)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    kg = get_knowledge_graph()
    res = await asyncio.to_thread(
        kg.consolidate,
        workspace_id=eff_ws,
        similarity_threshold=thresh,
        dry_run=bool(body.get("dry_run", False)),
        actor=_actor_principal(actor),
    )
    return JSONResponse(res)


@router.post("/v1/memories/sync-mesh")
async def sync_memories_mesh(request: Request):
    actor, _, err = authorize_route_actor(request, "memory:write")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)
    req_ws = str(body.get("workspace_id") or "").strip() or None
    if req_ws:
        actor, _, err = authorize_route_actor(request, "memory:write", workspace_id=req_ws)
        if err:
            return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    eff_ws, ok = _resolve_workspace(actor, req_ws)
    if not ok or eff_ws is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    kg = get_knowledge_graph()
    report = await asyncio.to_thread(kg.sync_with_mesh, workspace_id=eff_ws)
    return JSONResponse({"workspace_id": eff_ws, **report})


@router.get("/v1/memories/{memory_id}")
async def get_memory(request: Request, memory_id: str):
    actor, _, err = authorize_route_actor(request, "memory:read")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    ws_scope = _scoped_workspace_filter(actor)
    kg = get_knowledge_graph()
    detail = await asyncio.to_thread(kg.get_memory, memory_id, workspace_id=ws_scope)
    if detail is None or detail["memory"].get("deleted"):
        return JSONResponse({"error": "not_found"}, status_code=404)
    _, ok = _resolve_workspace(actor, detail["memory"].get("workspace_id"))
    if not ok:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse(detail)


@router.patch("/v1/memories/{memory_id}")
async def patch_memory(request: Request, memory_id: str):
    actor, _, err = authorize_route_actor(request, "memory:write")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)

    ws_scope = _scoped_workspace_filter(actor)
    kg = get_knowledge_graph()
    existing = await asyncio.to_thread(kg.get_memory, memory_id, workspace_id=ws_scope)
    if existing is None or existing["memory"].get("deleted"):
        return JSONResponse({"error": "not_found"}, status_code=404)
    target_ws = existing["memory"].get("workspace_id")
    _, ok = _resolve_workspace(actor, target_ws)
    if not ok:
        return JSONResponse({"error": "not_found"}, status_code=404)

    raw_tags = body.get("tags")
    if "tags" in body and raw_tags is not None and not isinstance(raw_tags, list):
        return JSONResponse({"error": "tags must be a list"}, status_code=400)
    raw_meta = body.get("metadata")
    if "metadata" in body and raw_meta is not None and not isinstance(raw_meta, dict):
        return JSONResponse({"error": "metadata must be an object"}, status_code=400)

    try:
        imp_val = _parse_float(body["importance"], field_name="importance") if "importance" in body else None
        conf_val = _parse_float(body["confidence"], field_name="confidence") if "confidence" in body else None
        val_t = _parse_float(body.get("valid_at"), field_name="valid_at")
        inval_t = _parse_float(body.get("invalid_at"), field_name="invalid_at")
        updated = await asyncio.to_thread(
            kg.update_memory,
            memory_id,
            workspace_id=ws_scope or target_ws,
            content=body.get("content"),
            summary=body.get("summary"),
            tags=raw_tags if "tags" in body else None,
            metadata=raw_meta if "metadata" in body else None,
            importance=imp_val,
            confidence=conf_val,
            valid_at=val_t,
            invalid_at=inval_t,
            actor=_actor_principal(actor),
        )
    except PermissionError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except KeyError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"memory": updated.to_dict()})


@router.delete("/v1/memories/{memory_id}")
async def delete_memory(request: Request, memory_id: str, hard: bool = False):
    actor, _, err = authorize_route_actor(request, "memory:write")
    if err:
        return JSONResponse({"error": "unauthorized" if err == 401 else "forbidden"}, status_code=err)
    ws_scope = _scoped_workspace_filter(actor)
    kg = get_knowledge_graph()
    existing = await asyncio.to_thread(kg.get_memory, memory_id, workspace_id=ws_scope)
    if existing is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    target_ws = existing["memory"].get("workspace_id")
    _, ok = _resolve_workspace(actor, target_ws)
    if not ok:
        return JSONResponse({"error": "not_found"}, status_code=404)
    deleted = await asyncio.to_thread(
        kg.delete_memory,
        memory_id,
        workspace_id=ws_scope or target_ws,
        hard=bool(hard),
        actor=_actor_principal(actor),
    )
    if not deleted:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse({"deleted": True, "memory_id": memory_id})


__all__ = ["router"]
