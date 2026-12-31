"""Token-usage aggregation routes — backed by UsageLedger (SQLite WAL).

Endpoints:
  GET /api/usage/summary          overall totals + per-model breakdown
  GET /api/usage/trend?bucket=day  time-series (day or hour buckets)
  GET /api/usage/by-kind           per call_kind breakdown
  GET /api/usage/harnesses?days=30   Claude Code and Codex sessions on this
                                   computer (models/usage/harnesses)
  GET  /api/usage/harnesses/session?agent=&id=   one session's files and messages
  POST /api/usage/harnesses/delete {agent, ids}  sessions to OpenProgram's trash
  POST /api/usage/harnesses/restore {key}        a trashed session put back
  POST /api/usage/harnesses/purge {key} | {all}  trashed sessions erased
                                   (models/usage/harnesses/manage.py)
  GET /api/usage/tuning?days=30    the compaction share and cache lifetime
                                   that would have cost the user's own
                                   calls the least (runtime/context/token_accounting/tuning.py)

All queries support ``since`` / ``until`` epoch-seconds query params.

Cost is split the way it is billed: ``billed_cost`` is what pay-per-token
providers charge (priced calls only), ``included_cost`` is the API list
price of calls a subscription already covers (shown as "Included", the
amount only in a tooltip), and ``unpriced_events`` counts pay-per-token
calls with no known price, so one unpriced call never hides the total.
``included_unpriced`` counts the covered calls the list price leaves out,
because their model has none in the catalog.
"""
from __future__ import annotations

from typing import Any

from fastapi import Body, Request
from fastapi import Query as QParam
from fastapi.responses import JSONResponse, Response


def _ledger():
    from openprogram.models.usage.ledger import default_ledger
    return default_ledger


def _harness_files_changed() -> None:
    """A report that began before must not answer the page's next request."""
    from openprogram.operations.utility_host.service import bulk

    bulk.raise_generation()


def _included(provider: str) -> bool:
    from openprogram.models.listing.provider_status import is_subscription
    return is_subscription(provider or "")


def _split_cost(rows) -> dict:
    """How the cost of rows grouped by provider divides (see the module docstring)."""
    billed = included = 0.0
    unpriced = included_unpriced = 0
    for r in rows:
        if _included(r.keys.get("provider") or ""):
            included += r.cost_total
            # A plan's own catalog often lists its models at zero: that is no list price either.
            included_unpriced += r.unknown_cost_events if r.cost_total else r.events
        else:
            billed += r.cost_total
            unpriced += r.unknown_cost_events
    return {"billed_cost": round(billed, 6), "included_cost": round(included, 6), "unpriced_events": unpriced,
            "included_unpriced": included_unpriced}


def _split_by(rows, keys: tuple[str, ...]) -> dict[tuple, dict]:
    """The cost split of rows also grouped by provider, keyed by ``keys``."""
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault(tuple(r.keys.get(k) or "" for k in keys), []).append(r)
    return {key: _split_cost(group) for key, group in groups.items()}


def _verify_scoped_workspace_sync(
    actor: dict[str, Any],
    required_scope: str,
    req_ws: str | None,
) -> tuple[str | None, JSONResponse | None]:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope

    actor_scopes = actor.get("scopes") if isinstance(actor, dict) else None
    is_scoped = (
        actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        or (isinstance(actor_scopes, (list, tuple, set, frozenset)) and "*" not in actor_scopes)
    )
    if not is_scoped:
        return req_ws, None

    actor_ws = actor.get("workspace_id") if isinstance(actor.get("workspace_id"), str) and actor.get("workspace_id") else None
    raw_ws_ids = actor.get("workspace_ids")
    ws_ids = [str(w).strip() for w in raw_ws_ids if isinstance(w, str) and str(w).strip()] if isinstance(raw_ws_ids, (list, tuple, set, frozenset)) else None

    if actor_ws is not None:
        if req_ws is not None and req_ws != actor_ws:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        if not authority_has_scope(actor, required_scope, workspace_id=actor_ws):
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return actor_ws, None
    if ws_ids is not None:
        if not ws_ids:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        if req_ws is not None:
            if req_ws not in ws_ids or not authority_has_scope(actor, required_scope, workspace_id=req_ws):
                return None, JSONResponse({"error": "forbidden"}, status_code=403)
            return req_ws, None
        if len(ws_ids) == 1:
            return ws_ids[0], None
        return None, JSONResponse({"error": "workspace_id required"}, status_code=400)
    return None, JSONResponse({"error": "forbidden"}, status_code=403)


def _resolve_usage_workspace(
    request: Request,
    required_scope: str,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
    """Authenticate caller and resolve the effective workspace_id filter for sync usage queries."""
    from openprogram.interfaces.server.rbac import require_route_scope

    req_ws = workspace_id.strip() if isinstance(workspace_id, str) and workspace_id.strip() else None
    if workspace_id is not None and req_ws is None:
        return None, None, JSONResponse({"error": "workspace_id must be non-empty"}, status_code=400)
    actor, _, auth_err = require_route_scope(request, required_scope, workspace_id=req_ws)
    if auth_err is not None or actor is None:
        return None, None, auth_err
    eff_ws, ws_err = _verify_scoped_workspace_sync(actor, required_scope, req_ws)
    if ws_err is not None:
        return None, None, ws_err
    return actor, eff_ws, None


def register(app):
    # Sync (``def``): the replay reads a month of calls; FastAPI runs it in
    # its threadpool instead of on the event loop.
    @app.get("/api/usage/tuning")
    def api_usage_tuning(request: Request, days: float = QParam(30.0)):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "usage:read")
        if auth_err is not None:
            return auth_err
        if not 1 <= days <= 90:
            return JSONResponse(content={"error": "days must be in [1, 90]"}, status_code=400)
        from openprogram.runtime.context.token_accounting.tuning import tune
        return JSONResponse(content=tune(days=days, ledger=_ledger()).to_dict())

    # Sync: waits in FastAPI's threadpool for the Utility host, which reads what
    # Claude Code or Codex appended first (docs/reference/design/integrations/third-party-harnesses.html).
    @app.get("/api/usage/harnesses")
    def api_usage_harnesses(
        request: Request,
        days: int = QParam(30),
        since: float | None = QParam(None),
        until: float | None = QParam(None),
    ):
        from openprogram.interfaces.server.rbac import require_owner_route
        from openprogram.operations.utility_host.service import JobFailed, harness_report

        _, auth_err = require_owner_route(request, "usage:read")
        if auth_err is not None:
            return auth_err
        days = max(1, min(int(days or 30), 92))
        try:
            return JSONResponse(content=harness_report(since, until, days))
        except JobFailed as exc:
            return JSONResponse(content={"error": str(exc)}, status_code=503)

    @app.get("/api/usage/harnesses/session")
    def api_usage_harness_session(
        request: Request,
        agent: str = QParam(""),
        id: str = QParam(""),  # noqa: A002 - the query's name
    ):
        from openprogram.interfaces.server.rbac import require_owner_route
        from openprogram.models.usage.harnesses.manage import details

        _, auth_err = require_owner_route(request, "usage:read")
        if auth_err is not None:
            return auth_err
        return JSONResponse(content=details(agent, id))

    # Moves, never deletes: a session's files go to OpenProgram's trash, refused while running.
    @app.post("/api/usage/harnesses/delete")
    def api_usage_harnesses_delete(request: Request, body: Any = Body(default=None)):
        from openprogram.interfaces.server.rbac import require_owner_route
        from openprogram.models.usage.harnesses.manage import DELETABLE, delete

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        agent = body.get("agent") if isinstance(body, dict) else None
        ids = body.get("ids") if isinstance(body, dict) else None
        if agent not in DELETABLE or not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return JSONResponse(content={"error": "agent must be one of claude_code, codex, agy and ids a list"},
                                status_code=400)
        try:
            return JSONResponse(content=delete(agent, ids))
        finally:
            _harness_files_changed()

    @app.post("/api/usage/harnesses/restore")
    def api_usage_harnesses_restore(request: Request, body: Any = Body(default=None)):
        from openprogram.interfaces.server.rbac import require_owner_route
        from openprogram.models.usage.harnesses.manage import ManageError, restore

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        key = body.get("key") if isinstance(body, dict) else None
        try:
            return JSONResponse(content=restore(str(key or "")))
        except ManageError as exc:
            return JSONResponse(content={"error": str(exc)}, status_code=409)
        finally:
            _harness_files_changed()

    @app.post("/api/usage/harnesses/purge")
    def api_usage_harnesses_purge(request: Request, body: Any = Body(default=None)):
        from openprogram.interfaces.server.rbac import require_owner_route
        from openprogram.models.usage.harnesses.manage import ManageError, purge

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        if not isinstance(body, dict) or not (isinstance(body.get("key"), str) or body.get("all") is True):
            return JSONResponse(content={"error": "body must name a key, or all: true"}, status_code=400)
        try:
            return JSONResponse(content={"erased": purge(None if body.get("all") is True else body["key"])})
        except ManageError as exc:
            return JSONResponse(content={"error": str(exc)}, status_code=404)
        finally:
            _harness_files_changed()

    # Sync: six aggregates over the whole ledger take a second or more, so
    # FastAPI runs them in its threadpool, never on the event loop.
    @app.get("/api/usage/summary")
    def api_usage_summary(
        request: Request,
        since: float | None = QParam(None),
        until: float | None = QParam(None),
        workspace_id: str | None = QParam(None),
    ):
        _, eff_ws, auth_err = _resolve_usage_workspace(request, "usage:read", workspace_id=workspace_id)
        if auth_err is not None:
            return auth_err
        lg = _ledger()
        kw: dict[str, Any] = dict(since=since, until=until)
        if eff_ws is not None:
            kw["filters"] = {"workspace_id": eff_ws}

        by_model = lg.query(group_by=["model_id", "provider"], **kw)
        totals = lg.query(**kw)
        by_kind = lg.query(group_by=["call_kind", "call_label"], **kw)
        by_label = lg.query(group_by=["call_label"], **kw)
        # Source and function rows split their cost as the totals do, so a
        # subscription's calls read "Included" there too.
        kind_split = _split_by(lg.query(group_by=["call_kind", "call_label", "provider"], **kw), ("call_kind", "call_label"))
        label_split = _split_by(lg.query(group_by=["call_label", "provider"], **kw), ("call_label",))

        tot = totals[0] if totals else None
        split = _split_cost(by_model)
        rows = []
        for r in by_model:
            rows.append({
                "included": _included(r.keys.get("provider") or ""),
                "unpriced_events": r.unknown_cost_events,
                "model": r.keys.get("model_id") or "",
                "provider": r.keys.get("provider") or "",
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cache_read_tokens": r.cache_read_tokens,
                "cache_write_tokens": r.cache_write_tokens,
                "total_tokens": r.total_tokens,
                "cost": r.cost_total,
                "events": r.events,
            })
        rows.sort(key=lambda r: r["total_tokens"], reverse=True)

        from openprogram.models.usage.event import call_kind_name

        kind_rows = []
        for r in by_kind:
            kind = r.keys.get("call_kind") or "direct"
            label = r.keys.get("call_label") or ""
            display = f"{kind}:{label}" if label else kind
            kind_rows.append({
                "kind": display,
                "name": {"en": call_kind_name(display), "zh": call_kind_name(display, 1)},
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "total_tokens": r.total_tokens,
                "cost": r.cost_total,
                "events": r.events,
                **kind_split.get((r.keys.get("call_kind") or "", label), {}),
            })
        kind_rows.sort(key=lambda r: r["total_tokens"], reverse=True)

        label_rows = []
        for r in by_label:
            label_rows.append({
                "label": r.keys.get("call_label") or "",
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "total_tokens": r.total_tokens,
                "cost": r.cost_total,
                "events": r.events,
                **label_split.get((r.keys.get("call_label") or "",), {}),
            })
        label_rows.sort(key=lambda r: r["total_tokens"], reverse=True)

        return JSONResponse(content={
            "totals": {
                "input_tokens": tot.input_tokens if tot else 0,
                "output_tokens": tot.output_tokens if tot else 0,
                "cache_read_tokens": tot.cache_read_tokens if tot else 0,
                "cache_write_tokens": tot.cache_write_tokens if tot else 0,
                "total_tokens": tot.total_tokens if tot else 0,
                "cost": tot.cost_total if tot else 0.0,
                "cost_known": tot.cost_known if tot else True,
                "unknown_cost_events": tot.unknown_cost_events if tot else 0,
                "events": tot.events if tot else 0,
                **split,
            },
            "by_model": rows,
            "by_kind": kind_rows,
            "by_label": label_rows,
            "kind_names": {kind: {"en": call_kind_name(kind), "zh": call_kind_name(kind, 1)}
                           for kind in {str(r.keys.get("call_kind") or "direct") for r in by_kind}},
        })

    # Sync, as the summary: a scan of the ledger off the event loop.
    @app.get("/api/usage/trend")
    def api_usage_trend(
        request: Request,
        bucket: str = QParam("day"),
        days: int = QParam(30),
        group: str = QParam(""),
        since: float | None = QParam(None),
        until: float | None = QParam(None),
        workspace_id: str | None = QParam(None),
    ):
        """Time-series usage with optional grouping dimension."""
        import time as _time

        _, eff_ws, auth_err = _resolve_usage_workspace(request, "usage:read", workspace_id=workspace_id)
        if auth_err is not None:
            return auth_err

        if bucket not in ("day", "hour"):
            bucket = "day"
        bucket_secs = 86400 if bucket == "day" else 3600
        days = max(1, min(int(days or 30), 366))

        VALID_GROUPS = {"model_id", "call_kind", "call_label"}
        group = group if group in VALID_GROUPS else ""

        now = _time.time()
        now_bucket = int(now // bucket_secs)
        start_bucket = now_bucket - (days - 1)
        win_since = since if since is not None else start_bucket * bucket_secs
        win_until = until if until is not None else (now_bucket + 1) * bucket_secs

        lg = _ledger()
        group_by = [bucket] + ([group] if group else [])
        q_filters = {"workspace_id": eff_ws} if eff_ws is not None else None
        rows = lg.query(group_by=group_by, since=win_since, until=win_until, filters=q_filters)
        # What pay-per-token providers charged per bucket (and category):
        # subscription calls and unpriced ones count nothing here.
        billed: dict[tuple, float] = {}
        for r in lg.query(group_by=group_by + ["provider"], since=win_since, until=win_until, filters=q_filters):
            if _included(r.keys.get("provider") or ""):
                continue
            key = (int(r.keys.get(bucket) or 0), r.keys.get(group) or "" if group else "")
            billed[key] = billed.get(key, 0.0) + r.cost_total

        lo = int(win_since // bucket_secs)
        hi = int((win_until - 1) // bucket_secs)

        if not group:
            by_bucket = {int(r.keys.get(bucket) or 0): r for r in rows}
            trend = []
            for b in range(lo, hi + 1):
                r = by_bucket.get(b)
                trend.append({
                    "ts": b * bucket_secs,
                    "input_tokens": r.input_tokens if r else 0,
                    "output_tokens": r.output_tokens if r else 0,
                    "cache_read_tokens": r.cache_read_tokens if r else 0,
                    "total_tokens": r.total_tokens if r else 0,
                    "cost": r.cost_total if r else 0.0,
                    "billed_cost": round(billed.get((b, ""), 0.0), 6),
                    "events": r.events if r else 0,
                })
            return JSONResponse(content={
                "bucket": bucket, "days": days, "group": "", "trend": trend,
            })

        # Grouped: build {category: {bucket_idx: row}} then emit per-category series.
        cats: dict[str, dict[int, object]] = {}
        for r in rows:
            cat = r.keys.get(group) or ""
            b_idx = int(r.keys.get(bucket) or 0)
            cats.setdefault(cat, {})[b_idx] = r

        series = {}
        for cat, bmap in sorted(cats.items(), key=lambda kv: -sum(
                (getattr(r, "total_tokens", 0) for r in kv[1].values()))):
            pts = []
            for b in range(lo, hi + 1):
                r = bmap.get(b)
                pts.append({
                    "ts": b * bucket_secs,
                    "total_tokens": r.total_tokens if r else 0,
                    "cost": r.cost_total if r else 0.0,
                    "billed_cost": round(billed.get((b, cat), 0.0), 6),
                    "events": r.events if r else 0,
                })
            series[cat] = pts

        return JSONResponse(content={
            "bucket": bucket, "days": days, "group": group, "series": series,
        })

    @app.get("/api/usage/export")
    def api_usage_export(
        request: Request,
        format: str = QParam("csv"),  # noqa: A002 - public query parameter
        since: float | None = QParam(None),
        until: float | None = QParam(None),
        workspace_id: str | None = QParam(None),
        principal_id: str | None = QParam(None),
        limit: int = QParam(5000),
    ):
        """Export billable usage events as RFC-4180 CSV or NDJSON."""
        import csv
        import io
        import json

        _, effective_ws, auth_err = _resolve_usage_workspace(request, "usage:export", workspace_id=workspace_id)
        if auth_err is not None:
            return auth_err
        fmt = str(format or "csv").strip().lower()
        if fmt not in {"csv", "jsonl"}:
            return JSONResponse({"error": "format must be csv or jsonl"}, status_code=400)
        events = _ledger().query_events(
            since=since,
            until=until,
            workspace_id=effective_ws,
            principal_id=principal_id,
            limit=max(1, min(int(limit or 5000), 50_000)),
        )
        if fmt == "jsonl":
            body = "\n".join(json.dumps(ev, ensure_ascii=False, default=str) for ev in events)
            return Response(
                content=body,
                media_type="application/x-ndjson; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="usage_export.jsonl"'},
            )
        cols = [
            "event_id", "ts", "workspace_id", "tenant_id", "principal_id",
            "session_id", "call_kind", "provider", "model_id",
            "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
            "total_tokens", "cost_total", "cost_source",
        ]
        from datetime import datetime, timezone

        def utc(seconds) -> str:
            """The time as spreadsheets read it; ``ts`` keeps the exact value."""
            return datetime.fromtimestamp(float(seconds), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([*cols, "time_utc"])
        for ev in events:
            writer.writerow([*(ev.get(c, "") if ev.get(c) is not None else "" for c in cols), utc(ev["ts"])])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="usage_export.csv"'},
        )

    @app.get("/api/usage/cache-health")
    def api_usage_cache_health(
        request: Request,
        since: float | None = QParam(None),
        workspace_id: str | None = QParam(None),
    ):
        """Return prompt prefix-cache hit ratio and break diagnostics."""
        _, effective_ws, auth_err = _resolve_usage_workspace(request, "usage:read", workspace_id=workspace_id)
        if auth_err is not None:
            return auth_err
        summary = _ledger().cache_health_summary(since=since, workspace_id=effective_ws)
        return JSONResponse({"ok": True, **summary})
