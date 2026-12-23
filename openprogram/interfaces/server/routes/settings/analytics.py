"""REST endpoints for trace analytics, prompt versioning A/B comparison, and model router health.

A handler without a body is a plain function, which the framework runs in a
thread. One with a body reads it and hands the rest to a thread.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.runtime.context.prompt_assembly.rollout_port import (
    reset_active_rollout_template,
    set_active_rollout_template,
)
from openprogram.state.org_hierarchy import workspace_belongs_to_org


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in {"api_key", "oidc", "saml"}
        and "*" not in (actor.get("scopes") or ())
    )


def _require_scope(
    request: Request,
    scope: str,
    *,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
    actor, _session, err_code = authorize_route_actor(request, scope, workspace_id=workspace_id)
    if err_code == 401:
        return None, None, JSONResponse({"error": "unauthorized"}, status_code=401)
    if err_code:
        return None, None, JSONResponse({"error": "forbidden"}, status_code=err_code)
    effective_ws = workspace_id
    if _is_scoped(actor):
        assert actor is not None
        actor_ws = actor.get("workspace_id")
        actor_org = actor.get("org_id")
        if isinstance(actor_ws, str) and actor_ws:
            if workspace_id is not None and workspace_id != actor_ws:
                return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
            effective_ws = actor_ws
        elif isinstance(actor_org, str) and actor_org:
            if workspace_id is not None and not workspace_belongs_to_org(workspace_id, actor_org):
                return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
        else:
            return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
    return actor, effective_ws, None


def _require_any_scope(
    request: Request,
    *scopes: str,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
    last_code = 403
    for scope in scopes:
        actor, _session, err_code = authorize_route_actor(request, scope, workspace_id=workspace_id)
        if err_code == 401:
            return None, None, JSONResponse({"error": "unauthorized"}, status_code=401)
        if err_code:
            last_code = err_code
            continue
        effective_ws = workspace_id
        if _is_scoped(actor):
            assert actor is not None
            actor_ws = actor.get("workspace_id")
            actor_org = actor.get("org_id")
            if isinstance(actor_ws, str) and actor_ws:
                if workspace_id is not None and workspace_id != actor_ws:
                    return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
                effective_ws = actor_ws
            elif isinstance(actor_org, str) and actor_org:
                if workspace_id is not None and not workspace_belongs_to_org(workspace_id, actor_org):
                    return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
            else:
                return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
        return actor, effective_ws, None
    return None, None, JSONResponse({"error": "forbidden"}, status_code=last_code)


def _filter_traces_for_actor(
    actor: dict[str, Any] | None,
    traces: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not _is_scoped(actor):
        return traces
    assert actor is not None
    actor_ws = actor.get("workspace_id")
    actor_org = actor.get("org_id")
    if isinstance(actor_ws, str) and actor_ws:
        return [t for t in traces if t.get("workspace_id") == actor_ws]
    if isinstance(actor_org, str) and actor_org:
        allowed: dict[str, bool] = {}
        kept: list[dict[str, Any]] = []
        for t in traces:
            ws = str(t.get("workspace_id") or "")
            if not ws:
                continue
            ok = allowed.get(ws)
            if ok is None:
                ok = workspace_belongs_to_org(ws, actor_org)
                allowed[ws] = ok
            if ok:
                kept.append(t)
        return kept
    return []


_MAX_ANALYTICS_BODY_BYTES = 1024 * 1024


def _parse_json_dict(raw: bytes) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    if len(raw) > _MAX_ANALYTICS_BODY_BYTES:
        return None, JSONResponse({"error": "request_body_too_large"}, status_code=413)
    try:
        body = json.loads(raw) if raw and raw.strip() else {}
    except Exception:
        return None, JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "body_must_be_object"}, status_code=400)
    return body, None


def register(app) -> None:
    @app.get("/api/analytics/traces")
    def list_traces(
        request: Request,
        workspace_id: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        prompt_hash: str | None = None,
        status: str | None = None,
        since: float | None = None,
        limit: int = 50,
    ):
        actor, eff_ws, err = _require_scope(request, "analytics:read", workspace_id=workspace_id)
        if err is not None:
            return err
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        tstore = get_trace_analytics_store()
        data = tstore.query_traces(
            workspace_id=eff_ws,
            model=model,
            prompt_version=prompt_version,
            prompt_hash=prompt_hash,
            status=status,
            since=since,
            limit=limit,
        )
        raw_traces = list(data.get("traces") or ())
        filtered = _filter_traces_for_actor(actor, raw_traces)
        if len(filtered) != len(raw_traces):
            data = {
                "traces": filtered,
                "summary": tstore._summarize(filtered),
            }
        return JSONResponse(data)

    @app.get("/api/analytics/traces/failure-clusters")
    def list_failure_clusters(
        request: Request,
        workspace_id: str | None = None,
        since: float | None = None,
        score_threshold: float = 0.5,
        limit: int = 200,
    ):
        actor, eff_ws, err = _require_scope(request, "analytics:read", workspace_id=workspace_id)
        if err is not None:
            return err
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store
        from openprogram.runtime.evals.clustering import cluster_failed_traces

        tstore = get_trace_analytics_store()
        data = tstore.query_traces(
            workspace_id=eff_ws,
            since=since,
            limit=max(1, min(1000, int(limit))),
        )
        traces = _filter_traces_for_actor(actor, list(data.get("traces") or ()))
        cand_ids = [
            str(t.get("trace_id") or "")
            for t in traces
            if t.get("trace_id")
            and (
                str(t.get("status") or "").lower() in {"failed", "error", "blocked", "timeout"}
                or (t.get("eval_score") is not None and float(t["eval_score"]) < float(score_threshold))
            )
        ]
        if cand_ids:
            span_map = tstore.get_error_spans_for_traces(cand_ids)
            for t in traces:
                tid = str(t.get("trace_id") or "")
                if tid in span_map:
                    t["spans"] = span_map[tid]
        clusters = cluster_failed_traces(traces, score_threshold=score_threshold)
        return JSONResponse({
            "clusters": clusters,
            "workspace_id": eff_ws,
            "total_traces_scanned": len(traces),
        })

    def _load_scoped_trace(
        trace_id: str,
        actor: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        trace = get_trace_analytics_store().get_trace(trace_id)
        if trace is None:
            return None, JSONResponse({"error": "trace_not_found"}, status_code=404)
        if _is_scoped(actor):
            assert actor is not None
            actor_ws = actor.get("workspace_id")
            actor_org = actor.get("org_id")
            trace_ws = str(trace.get("workspace_id") or "")
            if isinstance(actor_ws, str) and actor_ws:
                if trace_ws != actor_ws:
                    return None, JSONResponse({"error": "forbidden"}, status_code=403)
            elif isinstance(actor_org, str) and actor_org:
                if not workspace_belongs_to_org(trace_ws, actor_org):
                    return None, JSONResponse({"error": "forbidden"}, status_code=403)
            else:
                return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return trace, None

    @app.get("/api/analytics/traces/{trace_id}")
    def get_trace(trace_id: str, request: Request):
        actor, _eff_ws, err = _require_scope(request, "analytics:read")
        if err is not None:
            return err
        trace, trace_err = _load_scoped_trace(trace_id, actor)
        if trace_err is not None:
            return trace_err
        return JSONResponse({"trace": trace})

    @app.get("/api/analytics/traces/{trace_id}/tree")
    def get_trace_tree(trace_id: str, request: Request):
        actor, _eff_ws, err = _require_scope(request, "analytics:read")
        if err is not None:
            return err
        _trace, trace_err = _load_scoped_trace(trace_id, actor)
        if trace_err is not None:
            return trace_err
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        tree = get_trace_analytics_store().get_trace_tree(trace_id)
        if tree is None:
            return JSONResponse({"error": "trace_not_found"}, status_code=404)
        return JSONResponse({"trace": tree})

    @app.get("/api/analytics/traces/{trace_id}/feedback")
    def list_trace_feedback(trace_id: str, request: Request, limit: int = 100):
        actor, _eff_ws, err = _require_scope(request, "analytics:read")
        if err is not None:
            return err
        _trace, trace_err = _load_scoped_trace(trace_id, actor)
        if trace_err is not None:
            return trace_err
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        rows = get_trace_analytics_store().list_feedback(trace_id, limit=limit)
        return JSONResponse({"feedback": rows})

    @app.post("/api/analytics/traces/{trace_id}/feedback")
    async def add_trace_feedback(trace_id: str, request: Request):
        return await asyncio.to_thread(_add_trace_feedback, trace_id, request, await request.body())

    def _add_trace_feedback(trace_id: str, request: Request, raw: bytes):
        actor, actor_ws, err = _require_scope(request, "analytics:write")
        if err is not None:
            return err
        _trace, trace_err = _load_scoped_trace(trace_id, actor)
        if trace_err is not None:
            return trace_err
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        actor_id = str((actor or {}).get("principal_id") or "") or None
        try:
            rec = get_trace_analytics_store().add_feedback(
                trace_id,
                rating=str(body.get("rating") or ""),
                score=float(body["score"]) if body.get("score") is not None else None,
                comment=str(body.get("comment") or ""),
                tags=body.get("tags") if isinstance(body.get("tags"), list) else None,
                actor_id=actor_id,
                workspace_id=actor_ws,
            )
            return JSONResponse({"feedback": rec}, status_code=201)
        except KeyError:
            return JSONResponse({"error": "trace_not_found"}, status_code=404)
        except PermissionError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/api/analytics/traces/{trace_id}/promote-eval")
    async def promote_trace_eval(trace_id: str, request: Request):
        return await asyncio.to_thread(_promote_trace_eval, trace_id, request, await request.body())

    def _promote_trace_eval(trace_id: str, request: Request, raw: bytes):
        actor, _actor_ws, err = _require_scope(request, "analytics:write")
        if err is not None:
            return err
        trace, trace_err = _load_scoped_trace(trace_id, actor)
        if trace_err is not None or trace is None:
            return trace_err
        trace_ws = str(trace.get("workspace_id") or "default")
        _eval_actor, _eval_ws, eval_err = _require_scope(request, "evals:write", workspace_id=trace_ws)
        if eval_err is not None:
            return eval_err
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        try:
            res = get_trace_analytics_store().promote_trace_to_eval_case(
                trace_id,
                suite_id=str(body["suite_id"]).strip() if isinstance(body.get("suite_id"), str) and body["suite_id"].strip() else None,
                suite_name=str(body["suite_name"]).strip() if isinstance(body.get("suite_name"), str) and body["suite_name"].strip() else None,
                assertions=body.get("assertions") if isinstance(body.get("assertions"), list) else None,
                description=str(body.get("description") or ""),
            )
            return JSONResponse({"promotion": res}, status_code=201)
        except KeyError:
            return JSONResponse({"error": "trace_not_found"}, status_code=404)
        except PermissionError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.get("/api/analytics/prompts")
    def list_prompts(
        request: Request,
        name: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ):
        _actor, eff_ws, err = _require_scope(request, "analytics:read", workspace_id=workspace_id)
        if err is not None:
            return err
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        prompts = get_trace_analytics_store().list_prompts(
            name=name,
            workspace_id=eff_ws,
            limit=limit,
        )
        return JSONResponse({"prompts": prompts})

    @app.post("/api/analytics/prompts")
    async def register_prompt(request: Request):
        return await asyncio.to_thread(_register_prompt, request, await request.body())

    def _register_prompt(request: Request, raw: bytes):
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr
        req_ws = str(body.get("workspace_id") or "").strip() or None
        actor, eff_ws, err = _require_scope(request, "analytics:write", workspace_id=req_ws)
        if err is not None:
            return err
        name = str(body.get("name") or "").strip()
        version = str(body.get("version") or "").strip()
        template = body.get("template")
        if not name or not version or not isinstance(template, str):
            return JSONResponse(
                {"error": "name, version, and string template are required"},
                status_code=400,
            )
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        target_ws = eff_ws or str((actor or {}).get("workspace_id") or "default")
        record = get_trace_analytics_store().register_prompt(
            name,
            version,
            template,
            workspace_id=target_ws,
            metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
        )
        return JSONResponse({"prompt": record}, status_code=201)

    @app.get("/api/analytics/prompts/compare")
    def compare_prompts(
        request: Request,
        baseline: str = "",
        candidate: str = "",
        workspace_id: str | None = None,
    ):
        _actor, eff_ws, err = _require_scope(request, "analytics:read", workspace_id=workspace_id)
        if err is not None:
            return err
        if not baseline.strip() or not candidate.strip():
            return JSONResponse(
                {"error": "baseline and candidate query parameters are required"},
                status_code=400,
            )
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        comparison = get_trace_analytics_store().compare_prompts(
            baseline,
            candidate,
            workspace_id=eff_ws,
        )
        return JSONResponse(comparison)

    @app.get("/api/analytics/models/health")
    def model_router_health(request: Request):
        _actor, _ws, err = _require_scope(request, "analytics:read")
        if err is not None:
            return err
        from openprogram.models.providers.streaming.routing import get_adaptive_model_router

        return JSONResponse({"models": get_adaptive_model_router().snapshot()})

    def _resolve_workspace(
        actor_ws: str | None,
        requested: Any,
        *,
        actor: dict[str, Any] | None = None,
    ) -> tuple[str | None, JSONResponse | None]:
        req_ws = str(requested).strip() if isinstance(requested, str) and requested.strip() else None
        if actor_ws is not None:
            if req_ws is not None and req_ws != actor_ws:
                return None, JSONResponse({"error": "forbidden"}, status_code=403)
            return actor_ws, None
        target_ws = req_ws or "default"
        if _is_scoped(actor):
            assert actor is not None
            actor_org = actor.get("org_id")
            if not isinstance(actor_org, str) or not actor_org or not workspace_belongs_to_org(target_ws, actor_org):
                return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return target_ws, None

    @app.put("/api/analytics/prompts/{name}/rollout")
    async def upsert_prompt_rollout(name: str, request: Request):
        return await asyncio.to_thread(_upsert_prompt_rollout, name, request, await request.body())

    def _upsert_prompt_rollout(name: str, request: Request, raw: bytes):
        actor, actor_ws, err = _require_scope(request, "analytics:write")
        if err is not None:
            return err
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr
        ws_id, werr = _resolve_workspace(actor_ws, body.get("workspace_id"), actor=actor)
        if werr is not None:
            return werr
        from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

        try:
            res = get_prompt_rollout_manager().set_rollout(
                name,
                workspace_id=ws_id,
                baseline_version=int(body.get("baseline_version", 1)),
                canary_version=int(body["canary_version"]) if body.get("canary_version") is not None else None,
                canary_percent=int(body.get("canary_percent", 0)),
                min_samples=int(body.get("min_samples", 20)),
                max_error_rate=float(body.get("max_error_rate", 0.05)),
                max_p95_latency_ms=float(body.get("max_p95_latency_ms", 5000.0)),
                auto_rollback=bool(body.get("auto_rollback", True)),
                clear_outcomes=bool(body.get("clear_outcomes", True)),
            )
            return JSONResponse(res)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.get("/api/analytics/prompts/{name}/rollout")
    def get_prompt_rollout(name: str, request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_scope(request, "analytics:read")
        if err is not None:
            return err
        ws_id, werr = _resolve_workspace(actor_ws, workspace_id, actor=actor)
        if werr is not None:
            return werr
        from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

        try:
            res = get_prompt_rollout_manager().get_rollout(name, workspace_id=ws_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if res is None:
            return JSONResponse({"error": "rollout_not_found"}, status_code=404)
        return JSONResponse(res)

    @app.post("/api/analytics/prompts/{name}/resolve")
    async def resolve_prompt_rollout(name: str, request: Request):
        return await asyncio.to_thread(_resolve_prompt_rollout, name, request, await request.body())

    def _resolve_prompt_rollout(name: str, request: Request, raw: bytes):
        actor, actor_ws, err = _require_scope(request, "analytics:read")
        if err is not None:
            return err
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr
        ws_id, werr = _resolve_workspace(actor_ws, body.get("workspace_id"), actor=actor)
        if werr is not None:
            return werr
        from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

        try:
            res = get_prompt_rollout_manager().resolve_version(
                name,
                workspace_id=ws_id,
                sticky_key=body.get("sticky_key"),
                default_version=int(body.get("default_version", 1)),
            )
            return JSONResponse(res)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/api/analytics/prompts/{name}/rollout/evaluate")
    async def evaluate_prompt_rollout(name: str, request: Request):
        return await asyncio.to_thread(_evaluate_prompt_rollout, name, request, await request.body())

    def _evaluate_prompt_rollout(name: str, request: Request, raw: bytes):
        actor, actor_ws, err = _require_scope(request, "analytics:write")
        if err is not None:
            return err
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr
        ws_id, werr = _resolve_workspace(actor_ws, body.get("workspace_id"), actor=actor)
        if werr is not None:
            return werr
        from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

        manager = get_prompt_rollout_manager()
        try:
            if body.get("version") is not None and body.get("ok") is not None:
                recorded = manager.record_outcome(
                    name,
                    int(body["version"]),
                    ok=bool(body["ok"]),
                    latency_ms=float(body.get("latency_ms", 0.0)),
                    workspace_id=ws_id,
                    evaluate=True,
                )
                if recorded.get("evaluation") is not None:
                    return JSONResponse(recorded["evaluation"])
            res = manager.evaluate_canary(name, workspace_id=ws_id)
            return JSONResponse(res)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.put("/api/analytics/prompts/{name}/templates/{version}")
    async def put_prompt_template(name: str, version: int, request: Request):
        return await asyncio.to_thread(_put_prompt_template, name, version, request, await request.body())

    def _put_prompt_template(name: str, version: int, request: Request, raw: bytes):
        actor, actor_ws, err = _require_any_scope(request, "prompts:manage", "analytics:*")
        if err is not None:
            return err
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr
        ws_id, werr = _resolve_workspace(actor_ws, body.get("workspace_id"), actor=actor)
        if werr is not None:
            return werr
        from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

        try:
            res = get_prompt_rollout_manager().register_template(
                name,
                version,
                body.get("template_body", ""),
                workspace_id=ws_id,
                mode=str(body.get("mode") or "append"),
            )
            return JSONResponse(res)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.get("/api/analytics/prompts/{name}/templates/{version}")
    def get_prompt_template(name: str, version: int, request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_scope(request, "analytics:read")
        if err is not None:
            return err
        ws_id, werr = _resolve_workspace(actor_ws, workspace_id, actor=actor)
        if werr is not None:
            return werr
        from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

        try:
            res = get_prompt_rollout_manager().get_template(
                name,
                version,
                workspace_id=ws_id,
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if res is None:
            return JSONResponse({"error": "template_not_found"}, status_code=404)
        return JSONResponse(res)

    @app.post("/api/analytics/traces/{trace_id}/replay")
    async def replay_trace(trace_id: str, request: Request):
        planned = await asyncio.to_thread(_plan_replay, trace_id, request, await request.body())
        if isinstance(planned, JSONResponse):
            return planned
        return await _run_replay(trace_id, **planned)

    def _plan_replay(trace_id: str, request: Request, raw: bytes) -> JSONResponse | dict[str, Any]:
        """What the replay runs with, or the answer when nothing is to run."""
        actor, _actor_ws, err = _require_scope(request, "analytics:write")
        if err is not None:
            return err
        body, jerr = _parse_json_dict(raw)
        if jerr is not None or body is None:
            return jerr

        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        trace = get_trace_analytics_store().get_trace(trace_id)
        if not trace or not _filter_traces_for_actor(actor, [trace]):
            return JSONResponse({"error": "trace_not_found"}, status_code=404)

        trace_ws = str(trace.get("workspace_id") or "default")
        dry_run = bool(body.get("dry_run", True))
        req_model = str(body.get("model") or trace.get("model") or "main").strip() or "main"
        prompt_name = str(body.get("prompt_name") or req_model).strip() or req_model
        raw_pv = body.get("prompt_version")
        prompt_ver: int | None = None
        if raw_pv is not None:
            if isinstance(raw_pv, bool) or not isinstance(raw_pv, int) or raw_pv < 1:
                return JSONResponse({"error": "prompt_version must be a positive integer"}, status_code=400)
            prompt_ver = int(raw_pv)

        override_prompt = body.get("override_prompt")
        if override_prompt is not None and not isinstance(override_prompt, str):
            return JSONResponse({"error": "override_prompt must be a string"}, status_code=400)
        trace_meta = trace.get("metadata") if isinstance(trace.get("metadata"), dict) else {}
        input_text = str(
            override_prompt
            or trace.get("input_preview")
            or trace_meta.get("input_preview")
            or trace_meta.get("prompt")
            or ""
        ).strip()
        if not input_text:
            for sp in trace.get("spans") or ():
                if isinstance(sp, dict):
                    attrs = sp.get("attributes") if isinstance(sp.get("attributes"), dict) else {}
                    cand = attrs.get("input") or attrs.get("prompt") or sp.get("name")
                    if isinstance(cand, str) and cand.strip():
                        input_text = cand.strip()
                        break
        if not input_text:
            input_text = str(trace.get("agent_id") or trace_meta.get("agent_id") or "replay")

        tpl_spec = None
        if prompt_ver is not None:
            from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager

            tpl_spec = get_prompt_rollout_manager().get_template(
                prompt_name,
                prompt_ver,
                workspace_id=trace_ws,
            )

        from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store

        route_plan = get_gateway_routing_policy_store().resolve_effective_route(
            trace_ws,
            req_model,
            allow_shadow=False,
        )
        eff_model = str(route_plan.get("effective_model") or req_model)

        if dry_run:
            return JSONResponse({
                "ok": True,
                "dry_run": True,
                "baseline_trace_id": trace_id,
                "workspace_id": trace_ws,
                "baseline_model": trace.get("model"),
                "replay_model": eff_model,
                "prompt_version": prompt_ver,
                "template": tpl_spec,
                "route_plan": route_plan,
                "input_preview": input_text[:500],
            })

        _chat_actor, _chat_ws, chat_err = _require_scope(request, "chat:write", workspace_id=trace_ws)
        if chat_err is not None:
            return chat_err
        from openprogram.runtime.conversation.turn_admission.turn_input import input_too_large

        if input_too_large(input_text):
            return JSONResponse({"error": "replay_input_too_large"}, status_code=413)
        return {
            "actor": actor, "trace": trace, "trace_ws": trace_ws, "eff_model": eff_model,
            "input_text": input_text, "prompt_ver": prompt_ver, "tpl_spec": tpl_spec,
        }

    async def _run_replay(
        trace_id: str,
        *,
        actor: dict[str, Any] | None,
        trace: dict[str, Any],
        trace_ws: str,
        eff_model: str,
        input_text: str,
        prompt_ver: int | None,
        tpl_spec: dict[str, Any] | None,
    ) -> JSONResponse:
        import difflib
        import time
        from openprogram.interfaces.server.routes.openai_compatible import (
            TurnRun,
            _enforce_v1_model_policy,
            _new_conversation,
            _start,
            apply_v1_dlp_async,
            apply_v1_guardrails_async,
            resolve_target,
            v1_evaluate_budget_action,
        )
        from openprogram.state.audit_chain import get_audit_chain_store
        from openprogram.state.authority import build_worker_authority
        from openprogram.state.store.session.conversation_work import run_for_conversation

        replay_auth = build_worker_authority(actor, workspace_id=trace_ws)
        sanitized_input, dlp_in_err = await apply_v1_dlp_async(
            input_text, authority=replay_auth, direction="prompt_ingress"
        )
        if dlp_in_err is not None:
            return JSONResponse({"error": dlp_in_err.message, "code": dlp_in_err.code}, status_code=dlp_in_err.status)
        input_text = sanitized_input
        try:
            def allowed_target() -> str:
                target, _ = resolve_target(eff_model, None, actor=replay_auth)
                _enforce_v1_model_policy(target, replay_auth)
                return target

            target_agent = await run_for_conversation(None, allowed_target)
        except Exception as exc:
            return JSONResponse({"error": f"replay target unavailable: {exc}"}, status_code=400)

        _budget_hdrs, budget_err = await asyncio.to_thread(v1_evaluate_budget_action, replay_auth, target_agent)
        if budget_err is not None:
            return JSONResponse({"error": budget_err.message, "code": budget_err.code}, status_code=budget_err.status)

        t0 = time.monotonic()
        session_id = await asyncio.to_thread(lambda: _new_conversation(target_agent, authority=replay_auth))
        run = TurnRun(session_id)
        tpl_tok = None
        if isinstance(tpl_spec, dict) and tpl_spec.get("template_body"):
            tpl_tok = set_active_rollout_template(
                {
                    "version": prompt_ver,
                    "template_body": tpl_spec.get("template_body"),
                    "template_mode": tpl_spec.get("mode", "append"),
                    "prompt_hash": tpl_spec.get("prompt_hash"),
                }
            )
        try:
            run.execution_id = await run_for_conversation(
                session_id,
                lambda r, a, t, auth: _start(r, a, t, auth),
                run,
                target_agent,
                input_text,
                replay_auth,
            )
            async for kind, _val in run.events():
                if kind == "done":
                    break
        finally:
            if tpl_tok is not None:
                reset_active_rollout_template(tpl_tok)
            run.leave()

        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        trace_meta = trace.get("metadata") if isinstance(trace.get("metadata"), dict) else {}
        baseline_out = str(trace.get("output_preview") or trace_meta.get("output_preview") or "")
        replay_out = str(run.last_final_text or "")
        if replay_out:
            replay_out, dlp_out_err = await apply_v1_dlp_async(
                replay_out, authority=replay_auth, direction="response_egress"
            )
            if dlp_out_err is not None:
                return JSONResponse(
                    {"error": dlp_out_err.message, "code": dlp_out_err.code},
                    status_code=dlp_out_err.status,
                )
            replay_out, guard_err = await apply_v1_guardrails_async(
                replay_out, authority=replay_auth, trace_id=trace_id
            )
            if guard_err is not None:
                return JSONResponse(
                    {"error": guard_err.message, "code": guard_err.code},
                    status_code=guard_err.status,
                )
        diff_ratio = round(await asyncio.to_thread(
            lambda: difflib.SequenceMatcher(None, baseline_out[:4000], replay_out[:4000]).ratio()), 4)
        await asyncio.to_thread(
            lambda **entry: get_audit_chain_store().append(**entry),
            category="analytics",
            action="trace.replayed",
            outcome="failure" if run.last_error else "success",
            actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
            workspace_id=trace_ws,
            resource=trace_id,
            metadata={"replay_model": target_agent, "prompt_version": prompt_ver, "latency_ms": latency_ms},
        )
        return JSONResponse({
            "ok": not bool(run.last_error),
            "dry_run": False,
            "baseline_trace_id": trace_id,
            "workspace_id": trace_ws,
            "baseline_model": trace.get("model"),
            "replay_model": target_agent,
            "prompt_version": prompt_ver,
            "latency_ms": latency_ms,
            "diff_ratio": diff_ratio,
            "baseline_output_preview": baseline_out[:1000],
            "replay_output_preview": replay_out[:1000],
            "error": run.last_error,
        })


__all__ = ["register"]
