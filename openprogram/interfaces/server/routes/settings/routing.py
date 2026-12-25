"""Routing overview — which session and branch is talking to which model.

``GET /api/routing/overview`` feeds the Overview pane of Settings → LLM
Providers. It joins four sources that already exist:

* the session index — titles, entry point (``source`` / ``channel``) and
  whether a turn is running;
* each visible session's node graph — every branch tip and the model of the
  last reply on it;
* the usage ledger — provider calls in the window, child sessions (rows whose
  ``parent_session_id`` is a visible session), calls no listed session
  accounts for (shown together as background calls) and failover switches;
* the credential store — accounts per provider that are cooling down after a
  rate limit or need attention.

Only sessions that are running or were active inside the window are listed;
the rest are counted. The response never carries credential values.

The page reads it when told, not on a timer: :data:`TOPIC` is published to
the windows and signalled when a provider call or failover switch is
recorded (the usage ledger), a credential changes, or a session still
opening has opened; the page also reads when a turn begins or ends, which
every window already hears (``running_task`` frames). What changes only
with time (a lane that stops counting as live, an account's cooldown
ending) is named by ``recheck_in``, the seconds until the earliest such
moment.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

from fastapi import Query as QParam, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openprogram.host._platform import changes
from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.org_hierarchy import workspace_belongs_to_org

_log = logging.getLogger(__name__)

#: Signalled when what the overview shows changed (see the module docstring).
TOPIC = "routing"
changes.publish(TOPIC)

# A call this recent counts as in flight for a lane whose session index has
# no running flag (child sessions of a program run, for example).
_LIVE_SECONDS = 90
_MAX_SESSIONS = 8
_MAX_BRANCHES = 4

# (session_id, index updated_at) -> (session, branch lanes). Opening a session
# reads its whole node graph from disk, file by file; every read gives up the
# GIL, and on a server whose other threads are busy each one waits to get it
# back, so a cold open costs seconds. The index row's ``updated_at`` moves
# whenever the session does, so an unchanged session is never opened again.
_lane_cache: dict[tuple, tuple[dict | None, list[dict]]] = {}
# Cold sessions open on one background thread; a request waits at most
# _OPEN_BUDGET seconds for them and shows the rest from the index and the
# ledger until they are ready.
_OPEN_BUDGET = 1.5
_opener = ThreadPoolExecutor(max_workers=1, thread_name_prefix="routing-overview")
_opening: dict[tuple, Future] = {}


_OUTSIDE_HARNESSES = frozenset({
    "codex",
    "claude-code",
    "deepseek-harness",
    "gemini-cli",
    "antigravity",
    "hermes",
    "cursor",
    "grok",
    "opencode",
    "pi",
    "goose",
    "copilot",
})
_HARNESS_ALIASES = {
    "claude_code": "claude-code",
    "gemini_cli": "gemini-cli",
}


def _harness_provider(session: dict, meta: dict | None = None) -> str:
    """Resolve ``<harness>-harness`` for outside-harness sessions when no LLM provider is recorded."""
    settings = session.get("settings")
    raw = (
        (meta or {}).get("harness")
        or session.get("harness")
        or (settings.get("harness") if isinstance(settings, dict) else None)
        or session.get("source")
    )
    if not isinstance(raw, str):
        return ""
    norm = raw.strip().lower()
    norm = _HARNESS_ALIASES.get(norm, norm)
    if norm in _OUTSIDE_HARNESSES:
        return norm if norm.endswith("-harness") else f"{norm}-harness"
    if norm.endswith("-harness") and norm[:-8] in _OUTSIDE_HARNESSES:
        return norm
    if norm.startswith("acp-"):  # an agent the person added (runtime/harnesses/acp)
        return norm if norm.endswith("-harness") else f"{norm}-harness"
    return ""


def _split_model(value: Any) -> tuple[str, str]:
    if isinstance(value, dict):
        return str(value.get("provider") or ""), str(value.get("id") or value.get("model") or "")
    text = str(value or "")
    for sep in (":", "/"):
        if sep in text:
            provider, model = text.split(sep, 1)
            return provider, model
    return "", text


def _branch_lanes(db, session: dict) -> list[dict]:
    """One lane per open branch tip: its name and the model of the last reply
    on it. The longest chain is the trunk, shown as ``main``."""
    sid = session["id"]
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.session_node_writer import load_unfrozen
    from openprogram.state.store.session.nodes import is_spawn_branch_root

    tips = [t for t in db.list_branches(sid) if not t.get("archived")]
    tips.sort(key=lambda t: t.get("updated_at") or 0, reverse=True)
    nodes = load_unfrozen(SessionNodeWriter(db, sid)).nodes if tips else {}
    session_provider, session_model = _split_model(session.get("model"))
    lanes = []
    for tip in tips:
        head = tip["head_msg_id"]
        provider = model = ""
        last_llm_meta: dict | None = None
        depth, spawned, seen, cursor = 0, False, set(), head
        while cursor and cursor not in seen:
            seen.add(cursor)
            node = nodes.get(cursor)
            if node is None:
                break
            depth += 1
            meta = node.metadata or {}
            if not model and node.is_llm():
                provider = str(meta.get("provider") or "")
                model = str(meta.get("model") or node.name or "")
                last_llm_meta = meta
            if is_spawn_branch_root(meta):
                spawned = True
            cursor = node.predecessor
        if not model:
            provider, model = session_provider, session_model
        if not model:
            continue
        if not provider:
            provider = session_provider or _harness_provider(session, last_llm_meta)
        lanes.append({
            "kind": "sub_agent" if spawned else "branch",
            "id": head,
            "name": tip.get("name") or "",
            "provider": provider,
            "model": model,
            "depth": depth,
            "updated_at": tip.get("updated_at") or 0,
            "active": head == session.get("head_id"),
        })
    trunk = max((l for l in lanes if l["kind"] == "branch"), key=lambda l: l["depth"], default=None)
    for lane in lanes:
        lane["trunk"] = lane is trunk
    return lanes


def _open_session(db, sid: str, key: tuple) -> None:
    session = db.get_session(sid)
    try:
        lanes = _branch_lanes(db, session) if session is not None else []
    except Exception:
        lanes = []
    if len(_lane_cache) > 256:
        _lane_cache.clear()
    _lane_cache[key] = (session, lanes)
    # A page shown in part reads again now that this session is ready.
    changes.signal(TOPIC)


def _session_lanes(db, sids: list[str], by_id: dict) -> dict[str, tuple[dict | None, list[dict]]]:
    """Each session and its branch lanes, opened only when the index says it
    changed since the last look. Sessions still opening when the budget runs
    out are left out of the result."""
    keys = {sid: (sid, (by_id.get(sid) or {}).get("updated_at")) for sid in sids}
    pending = []
    for sid, key in keys.items():
        if key in _lane_cache:
            continue
        future = _opening.get(key)
        if future is None:
            future = _opening[key] = _opener.submit(_open_session, db, sid, key)
            future.add_done_callback(lambda _f, key=key: _opening.pop(key, None))
        pending.append(future)
    if pending:
        wait(pending, timeout=_OPEN_BUDGET)
    out = {}
    for sid, key in keys.items():
        cached = _lane_cache.get(key)
        if cached is not None:
            session, lanes = cached
            out[sid] = (session, [dict(lane) for lane in lanes])
    return out


def _accounts(providers: list[str]) -> dict[str, list[dict]]:
    """Each provider's credentials, in order, and whether each can take
    requests now: ``{label, status, until_ms}`` with ``status`` one of
    ready / cooling / quota / invalid_key / needs_login."""
    try:
        from openprogram.models.auth.account.aliases import resolve
        from openprogram.models.auth.selection import state_of
        from openprogram.models.auth.store import get_store
        store = get_store()
    except Exception:
        return {p: [] for p in providers}
    now_ms = int(time.time() * 1000)
    out: dict[str, list[dict]] = {}
    for p in providers:
        if not p or p.endswith("-harness"):
            out[p] = []
            continue
        rows = []
        for cred in store.get(resolve(p)).credentials:
            if not cred.enabled:
                continue
            status = state_of(cred, now_ms)
            until = int(cred.cooldown_until_ms or 0)
            rows.append({"label": cred.display_label(), "status": status,
                         "until_ms": until if status in ("cooling", "quota") and until > now_ms else 0})
        out[p] = rows
    return out


def _recheck_in(now: float, last_call: dict[str, float], sessions: list[dict],
                accounts: dict[str, list[dict]]) -> float | None:
    """Seconds until the overview changes with time alone: a lane live only
    because of a recent call stops being live, or an account's cooldown
    ends. ``None`` when nothing waits on the clock."""
    moments = []
    for session in sessions:
        for lane in session["lanes"]:
            if lane.get("live") and not session.get("running"):
                last = max(lane.get("updated_at") or 0, last_call.get(session["id"], 0))
                moments.append(last + _LIVE_SECONDS)
    for rows in accounts.values():
        moments.extend(row["until_ms"] / 1000 for row in rows if row.get("until_ms"))
    future = [moment - now for moment in moments if moment > now]
    return round(min(future), 3) if future else None


def build_overview(window: float) -> dict:
    from openprogram.models.usage.ledger import default_ledger
    from openprogram.runtime.context.session_database import default_db

    now = time.time()
    since = now - window
    db = default_db()
    activity = default_ledger.session_activity(since=since)
    events = default_ledger.route_events(since=since, limit=50)

    rows = db.list_sessions(limit=100000)
    by_id = {r["id"]: r for r in rows}
    last_call: dict[str, float] = {}
    children: dict[str, dict[tuple, dict]] = {}
    own_calls: dict[str, dict] = {}
    for row in activity:
        sid, parent = row.get("session_id"), row.get("parent_session_id")
        if not sid:
            continue
        last_call[sid] = max(last_call.get(sid, 0), row["last_ts"])
        if parent and parent != sid:
            last_call[parent] = max(last_call.get(parent, 0), row["last_ts"])
            group = children.setdefault(parent, {})
            lane = group.setdefault((row["provider"], row["model_id"]), {
                "sessions": set(), "last_ts": 0.0, "events": 0})
            lane["sessions"].add(sid)
            lane["last_ts"] = max(lane["last_ts"], row["last_ts"])
            lane["events"] += row["events"]
        elif sid not in own_calls or row["last_ts"] > own_calls[sid]["last_ts"]:
            own_calls[sid] = row

    child_ids = {sid for group in children.values() for lane in group.values() for sid in lane["sessions"]}
    candidates = {
        r["id"] for r in rows
        if r.get("status") == "running" or (r.get("updated_at") or 0) >= since
    } | set(last_call)
    candidates -= {sid for sid in child_ids if sid not in children}

    def recency(sid: str) -> tuple:
        row = by_id.get(sid) or {}
        return (row.get("status") == "running",
                max(row.get("updated_at") or 0, last_call.get(sid, 0)))

    visible = sorted(candidates, key=recency, reverse=True)[:_MAX_SESSIONS]
    opened = _session_lanes(db, visible, by_id)
    partial = False
    sessions = []
    for sid in visible:
        row = by_id.get(sid)
        if sid in opened:
            session, lanes = opened[sid]
        else:
            # Still opening: the index row and the ledger stand in, and the
            # client asks again soon.
            partial = True
            session, lanes = row, []
        if session is None:
            continue
        running = (row or {}).get("status") == "running"
        hidden_branches = max(0, len(lanes) - _MAX_BRANCHES)
        lanes = sorted(lanes, key=lambda l: (l["active"], l["updated_at"]), reverse=True)[:_MAX_BRANCHES]
        recent = last_call.get(sid, 0) >= now - _LIVE_SECONDS
        for lane in lanes:
            lane["live"] = lane["active"] and (running or recent)
        if not lanes and sid in own_calls:
            call = own_calls[sid]
            lanes.append({
                "kind": "calls", "id": "calls", "name": "", "trunk": False,
                "provider": call["provider"], "model": call["model_id"],
                "updated_at": call["last_ts"], "active": True,
                "live": call["last_ts"] >= now - _LIVE_SECONDS,
            })
        for (provider, model), lane in sorted(children.get(sid, {}).items(),
                                             key=lambda kv: kv[1]["last_ts"], reverse=True):
            lanes.append({
                "kind": "children", "id": f"children:{provider}:{model}", "name": "",
                "trunk": False, "provider": provider, "model": model,
                "count": len(lane["sessions"]), "events": lane["events"],
                "updated_at": lane["last_ts"], "active": False,
                "live": lane["last_ts"] >= now - _LIVE_SECONDS,
            })
        if not lanes:
            continue
        sessions.append({
            "id": sid,
            "title": session.get("title") or "",
            "source": session.get("source") or "",
            "channel": session.get("channel") or (row or {}).get("channel") or "",
            "running": running,
            "updated_at": max(session.get("updated_at") or 0, last_call.get(sid, 0)),
            "lanes": lanes,
            "hidden_branches": hidden_branches,
        })

    # Calls no listed session accounts for: program runtimes ("op-…" ids),
    # titling, memory and other background work. One pseudo-session keeps
    # the map's total honest instead of dropping them.
    shown = {s["id"] for s in sessions}
    background: dict[tuple, dict] = {}
    for row in activity:
        sid, parent = row.get("session_id"), row.get("parent_session_id")
        if (sid and sid in shown) or (parent and parent in shown):
            continue
        lane = background.setdefault((row["provider"], row["model_id"]), {"events": 0, "last_ts": 0.0})
        lane["events"] += row["events"]
        lane["last_ts"] = max(lane["last_ts"], row["last_ts"])
    if background:
        sessions.append({
            "id": "background", "kind": "background", "title": "", "source": "", "channel": "",
            "running": False, "updated_at": max(l["last_ts"] for l in background.values()),
            "hidden_branches": 0,
            "lanes": [
                {"kind": "background", "id": f"background:{provider}:{model}", "name": "",
                 "trunk": False, "provider": provider, "model": model, "events": lane["events"],
                 "updated_at": lane["last_ts"], "active": False,
                 "live": lane["last_ts"] >= now - _LIVE_SECONDS}
                for (provider, model), lane in sorted(background.items(),
                                                     key=lambda kv: kv[1]["last_ts"], reverse=True)
            ],
        })

    providers = sorted({lane["provider"] for s in sessions for lane in s["lanes"] if lane["provider"]}
                       | {e[k] for e in events for k in ("from_provider", "to_provider") if e[k]})
    titles = {s["id"]: s["title"] for s in sessions}
    accounts = _accounts(providers)
    return {
        "now": now,
        "window": window,
        "sessions": sessions,
        "idle_sessions": max(0, len(rows) - len(shown)),
        "accounts": accounts,
        "events": [
            {**e, "session_title": titles.get(e.get("session_id") or "")
             or titles.get(e.get("parent_session_id") or "") or ""}
            for e in events[:8]
        ],
        "partial": partial,
        "recheck_in": _recheck_in(now, last_call, sessions, accounts),
        "stats": {
            "requests": sum(int(r["events"]) for r in activity),
            "reroutes": len(events),
        },
    }


def register(app):
    # A credential's state (a cooldown, a sign-in, a key turned off) shows
    # in the overview's accounts.
    try:
        from openprogram.models.auth.store import get_store
        get_store().subscribe(lambda _event: changes.signal(TOPIC))
    except Exception:  # noqa: BLE001 - the overview still reads on its other changes
        _log.debug("routing overview does not follow credential changes", exc_info=True)

    @app.get("/api/routing/overview")
    def api_routing_overview(window: float = QParam(1800, ge=60, le=7 * 86400)):
        return JSONResponse(content=build_overview(window))

    @app.get("/api/routing/health")
    def api_routing_health(request: Request):
        from openprogram.models.providers.streaming.routing import get_adaptive_model_router
        from openprogram.state.authority import authority_has_scope

        authority = (request.scope.get("state") or {}).get("authority")
        if isinstance(authority, dict) and (
            authority.get("speaker_kind") in {"api_key", "oidc", "saml"}
            or authority.get("authority_tier") != "owner"
        ):
            if not authority_has_scope(authority, "read:*"):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        router = get_adaptive_model_router()
        router.sync_from_shared()
        return JSONResponse({
            "routes": router.snapshot(),
            "summary": router.sla_summary(),
        })

    def _is_scoped(actor: dict[str, Any] | None) -> bool:
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        return (
            isinstance(actor, dict)
            and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
            and "*" not in (actor.get("scopes") or ())
        )

    def _require_any_scope(
        request: Request,
        *scopes: str,
    ) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
        last_code = 403
        for sc in scopes:
            actor, _session, err_code = authorize_route_actor(request, sc)
            if err_code == 401:
                return None, None, JSONResponse({"error": "unauthorized"}, status_code=401)
            if err_code == 0 and actor is not None:
                actor_ws = actor.get("workspace_id") if _is_scoped(actor) else None
                eff_ws = str(actor_ws).strip() if isinstance(actor_ws, str) and actor_ws.strip() else None
                if _is_scoped(actor) and eff_ws is None:
                    org = actor.get("org_id")
                    if not isinstance(org, str) or not org.strip():
                        return None, None, JSONResponse({"error": "forbidden"}, status_code=403)
                return actor, eff_ws, None
            last_code = err_code or 403
        return None, None, JSONResponse({"error": "forbidden"}, status_code=last_code)

    def _resolve_workspace(
        actor: dict[str, Any] | None,
        actor_ws: str | None,
        requested: Any,
        *,
        allow_wildcard: bool = False,
    ) -> tuple[str | None, JSONResponse | None]:
        req_ws = str(requested).strip() if isinstance(requested, str) and requested.strip() else None
        if req_ws == "*" and allow_wildcard:
            if not _is_scoped(actor):
                return "*", None
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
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

    class RoutingPolicyUpdateRequest(BaseModel):
        workspace_id: str = "default"
        fallback_chains: dict[str, list[str]] = Field(default_factory=dict)
        hedged_models: dict[str, dict[str, Any]] = Field(default_factory=dict)
        shadow_mirrors: dict[str, dict[str, Any]] = Field(default_factory=dict)
        soft_budget_ratio: float = 0.80
        downgrade_model_map: dict[str, str] = Field(default_factory=dict)

    class RoutingCacheInvalidateRequest(BaseModel):
        workspace_id: str = "default"

    def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
        return {
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": model_cls.model_json_schema()}},
            }
        }

    @app.get("/api/routing/policy")
    async def api_get_routing_policy(request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_any_scope(request, "analytics:read", "read:*", "routing:manage")
        if err is not None:
            return err
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, workspace_id, allow_wildcard=True)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)
        from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store

        pol = await asyncio.to_thread(get_gateway_routing_policy_store().get_policy, ws_id)
        return JSONResponse({"workspace_id": ws_id, "policy": pol.to_dict() if pol is not None else None})

    _MAX_ROUTING_BODY_BYTES = 256 * 1024

    @app.put("/api/routing/policy", openapi_extra=_openapi_body(RoutingPolicyUpdateRequest))
    async def api_put_routing_policy(request: Request):
        actor, actor_ws, err = _require_any_scope(request, "routing:manage", "system:reload")
        if err is not None:
            return err
        try:
            raw = await request.body()
            if len(raw) > _MAX_ROUTING_BODY_BYTES:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body = json.loads(raw) if raw and raw.strip() else {}
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, body.get("workspace_id"), allow_wildcard=True)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)

        def _save_policy() -> dict[str, Any]:
            from openprogram.models.providers.streaming.budget import get_spend_circuit_breaker
            from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store
            from openprogram.state.audit_chain import get_audit_chain_store

            pol = get_gateway_routing_policy_store().upsert_policy(
                ws_id,
                fallback_chains=body.get("fallback_chains"),
                hedged_models=body.get("hedged_models"),
                shadow_mirrors=body.get("shadow_mirrors"),
                soft_budget_ratio=body.get("soft_budget_ratio", 0.80),
                downgrade_model_map=body.get("downgrade_model_map"),
            )
            if ws_id == "*":
                get_spend_circuit_breaker().configure_soft_budget(
                    soft_budget_ratio=pol.soft_budget_ratio,
                    downgrade_model_map=pol.downgrade_model_map,
                )
            get_audit_chain_store().append(
                category="routing",
                action="routing.policy.updated",
                outcome="success",
                actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                workspace_id=ws_id,
                resource=ws_id,
                metadata={"version": pol.version},
            )
            return pol.to_dict()

        try:
            saved = await asyncio.to_thread(_save_policy)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "policy": saved})

    @app.delete("/api/routing/policy")
    async def api_delete_routing_policy(request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_any_scope(request, "routing:manage", "system:reload")
        if err is not None:
            return err
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, workspace_id, allow_wildcard=True)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)

        def _remove() -> bool:
            from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store
            from openprogram.state.audit_chain import get_audit_chain_store

            deleted = get_gateway_routing_policy_store().delete_policy(ws_id)
            if deleted:
                get_audit_chain_store().append(
                    category="routing",
                    action="routing.policy.deleted",
                    outcome="success",
                    actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                    workspace_id=ws_id,
                    resource=ws_id,
                )
            return deleted

        if not await asyncio.to_thread(_remove):
            return JSONResponse({"error": "not_found", "workspace_id": ws_id}, status_code=404)
        return JSONResponse({"ok": True, "workspace_id": ws_id, "deleted": True})

    @app.get("/api/routing/shadow/summary")
    async def api_routing_shadow_summary(request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_any_scope(request, "analytics:read", "read:*", "routing:manage")
        if err is not None:
            return err
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, workspace_id)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)
        from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store

        summary = await asyncio.to_thread(
            get_gateway_routing_policy_store().shadow_summary,
            workspace_id=ws_id if workspace_id is not None or _is_scoped(actor) else None,
        )
        return JSONResponse(summary)

    @app.get("/api/routing/cache/stats")
    async def api_routing_cache_stats(request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_any_scope(request, "analytics:read", "read:*", "routing:manage")
        if err is not None:
            return err
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, workspace_id)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)
        from openprogram.models.providers.streaming.response_cache import get_gateway_response_cache

        eff_filter = ws_id if (workspace_id is not None or _is_scoped(actor)) else None
        stats = await asyncio.to_thread(get_gateway_response_cache().stats, workspace_id=eff_filter)
        return JSONResponse(stats)

    @app.post("/api/routing/cache/invalidate", openapi_extra=_openapi_body(RoutingCacheInvalidateRequest))
    async def api_routing_cache_invalidate(request: Request):
        actor, actor_ws, err = _require_any_scope(request, "routing:manage", "system:reload")
        if err is not None:
            return err
        try:
            raw = await request.body()
            if len(raw) > _MAX_ROUTING_BODY_BYTES:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body = json.loads(raw) if raw and raw.strip() else {}
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, body.get("workspace_id"))
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)

        def _purge() -> int:
            from openprogram.models.providers.streaming.response_cache import get_gateway_response_cache
            from openprogram.state.audit_chain import get_audit_chain_store

            removed = get_gateway_response_cache().invalidate_workspace(ws_id)
            get_audit_chain_store().append(
                category="routing",
                action="routing.cache.invalidated",
                outcome="success",
                actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                workspace_id=ws_id,
                resource=ws_id,
                metadata={"removed": removed},
            )
            return removed

        removed = await asyncio.to_thread(_purge)
        return JSONResponse({"ok": True, "workspace_id": ws_id, "removed": removed})

    class CascadePolicyUpdateRequest(BaseModel):
        workspace_id: str = "default"
        enabled: bool = True
        algorithm: str = "linucb"
        alpha: float = 1.0
        cost_weight: float = 0.35
        latency_weight: float = 0.15
        escalation_confidence_threshold: float = 0.65
        max_cascades: int = 2
        prefer_mesh_gpu: bool = True
        tiers: list[dict[str, Any]] = Field(default_factory=list)
        frontier_baseline_model: str = ""
        frontier_baseline_cost_per_1k: float = 0.015

    class CascadeFeedbackRequest(BaseModel):
        workspace_id: str = "default"
        decision_id: str
        quality_score: float = 1.0
        accepted: bool | None = None
        feedback_note: str | None = None

    class CascadeSimulateRequest(BaseModel):
        workspace_id: str = "default"
        prompts: list[Any] = Field(default_factory=list)
        policy: dict[str, Any] | None = None
        available_models: list[str] | None = None
        seed: int = 42

    @app.get("/api/routing/cascade/policy")
    async def api_get_cascade_policy(request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_any_scope(request, "analytics:read", "read:*", "routing:manage")
        if err is not None:
            return err
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, workspace_id, allow_wildcard=True)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)
        from openprogram.state.bandit_routing import get_bandit_routing_store

        try:
            pol = await asyncio.to_thread(get_bandit_routing_store().get_policy, ws_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"workspace_id": ws_id, "policy": pol.to_dict() if pol is not None else None})

    @app.put("/api/routing/cascade/policy", openapi_extra=_openapi_body(CascadePolicyUpdateRequest))
    async def api_put_cascade_policy(request: Request):
        actor, actor_ws, err = _require_any_scope(request, "routing:manage", "system:reload")
        if err is not None:
            return err
        try:
            raw = await request.body()
            if len(raw) > _MAX_ROUTING_BODY_BYTES:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body = json.loads(raw) if raw and raw.strip() else {}
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, body.get("workspace_id"), allow_wildcard=True)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)

        def _save_cascade_policy() -> dict[str, Any]:
            from openprogram.state.audit_chain import get_audit_chain_store
            from openprogram.state.bandit_routing import get_bandit_routing_store

            pol = get_bandit_routing_store().upsert_policy(
                ws_id,
                enabled=body.get("enabled", True),
                algorithm=body.get("algorithm", "linucb"),
                alpha=body.get("alpha", 1.0),
                cost_weight=body.get("cost_weight", 0.35),
                latency_weight=body.get("latency_weight", 0.15),
                escalation_confidence_threshold=body.get("escalation_confidence_threshold", 0.65),
                max_cascades=body.get("max_cascades", 2),
                prefer_mesh_gpu=body.get("prefer_mesh_gpu", True),
                tiers=body.get("tiers"),
                frontier_baseline_model=body.get("frontier_baseline_model", ""),
                frontier_baseline_cost_per_1k=body.get("frontier_baseline_cost_per_1k", 0.015),
            )
            get_audit_chain_store().append(
                category="routing",
                action="routing.cascade_policy.updated",
                outcome="success",
                actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                workspace_id=ws_id,
                resource=ws_id,
                metadata={"version": pol.version, "algorithm": pol.algorithm},
            )
            return pol.to_dict()

        try:
            saved = await asyncio.to_thread(_save_cascade_policy)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "policy": saved})

    @app.delete("/api/routing/cascade/policy")
    async def api_delete_cascade_policy(request: Request, workspace_id: str | None = None):
        actor, actor_ws, err = _require_any_scope(request, "routing:manage", "system:reload")
        if err is not None:
            return err
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, workspace_id, allow_wildcard=True)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)

        def _remove() -> bool:
            from openprogram.state.audit_chain import get_audit_chain_store
            from openprogram.state.bandit_routing import get_bandit_routing_store

            deleted = get_bandit_routing_store().delete_policy(ws_id)
            if deleted:
                get_audit_chain_store().append(
                    category="routing",
                    action="routing.cascade_policy.deleted",
                    outcome="success",
                    actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                    workspace_id=ws_id,
                    resource=ws_id,
                )
            return deleted

        try:
            deleted = await asyncio.to_thread(_remove)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not deleted:
            return JSONResponse({"error": "not_found", "workspace_id": ws_id}, status_code=404)
        return JSONResponse({"ok": True, "workspace_id": ws_id, "deleted": True})

    @app.get("/api/routing/cascade/savings")
    async def api_get_cascade_savings(
        request: Request,
        workspace_id: str | None = None,
        window_hours: float | None = None,
    ):
        actor, actor_ws, err = _require_any_scope(request, "analytics:read", "read:*", "routing:manage")
        if err is not None:
            return err
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, workspace_id)
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)
        from openprogram.state.bandit_routing import get_bandit_routing_store

        try:
            summary = await asyncio.to_thread(
                get_bandit_routing_store().savings_summary,
                ws_id,
                window_hours=window_hours,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(summary)

    @app.post("/api/routing/cascade/feedback", openapi_extra=_openapi_body(CascadeFeedbackRequest))
    async def api_post_cascade_feedback(request: Request):
        actor, actor_ws, err = _require_any_scope(request, "routing:manage", "analytics:write", "chat:write")
        if err is not None:
            return err
        try:
            raw = await request.body()
            if len(raw) > _MAX_ROUTING_BODY_BYTES:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body = json.loads(raw) if raw and raw.strip() else {}
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, body.get("workspace_id"))
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)
        decision_id = str(body.get("decision_id") or "").strip()
        if not decision_id:
            return JSONResponse({"error": "decision_id_required"}, status_code=400)
        q_raw = body.get("quality_score")
        if isinstance(q_raw, bool) or not isinstance(q_raw, (int, float)):
            return JSONResponse({"error": "quality_score must be a finite number in [0.0, 1.0]"}, status_code=400)
        q_score = float(q_raw)
        if not math.isfinite(q_score) or q_score < 0.0 or q_score > 1.0:
            return JSONResponse({"error": "quality_score must be within [0.0, 1.0]"}, status_code=400)
        accepted = body.get("accepted")
        if accepted is not None and not isinstance(accepted, bool):
            return JSONResponse({"error": "accepted must be a boolean or null"}, status_code=400)
        note = body.get("feedback_note")
        if note is not None and not isinstance(note, str):
            return JSONResponse({"error": "feedback_note must be a string"}, status_code=400)

        from openprogram.models.providers.streaming.bandit_router import (
            DuplicateFeedbackError,
            get_bandit_model_router,
        )

        def _apply_feedback() -> dict[str, Any] | None:
            from openprogram.state.audit_chain import get_audit_chain_store

            updated = get_bandit_model_router().submit_feedback(
                decision_id,
                workspace_id=ws_id,
                quality_score=q_score,
                accepted=accepted,
                feedback_note=note,
            )
            if updated is None:
                return None
            get_audit_chain_store().append(
                category="routing",
                action="routing.cascade_feedback.submitted",
                outcome="success",
                actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                workspace_id=ws_id,
                resource=decision_id,
                metadata={"quality_score": q_score, "accepted": accepted},
            )
            return updated.to_dict()

        try:
            updated = await asyncio.to_thread(_apply_feedback)
        except DuplicateFeedbackError:
            return JSONResponse({"error": "feedback_already_submitted", "decision_id": decision_id}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if updated is None:
            return JSONResponse({"error": "decision_not_found", "decision_id": decision_id}, status_code=404)
        return JSONResponse({"ok": True, "decision": updated})

    @app.post("/api/routing/cascade/simulate", openapi_extra=_openapi_body(CascadeSimulateRequest))
    async def api_post_cascade_simulate(request: Request):
        actor, actor_ws, err = _require_any_scope(request, "analytics:read", "read:*", "routing:manage")
        if err is not None:
            return err
        try:
            raw = await request.body()
            if len(raw) > _MAX_ROUTING_BODY_BYTES:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body = json.loads(raw) if raw and raw.strip() else {}
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)
        ws_id, werr = await asyncio.to_thread(
            lambda: _resolve_workspace(actor, actor_ws, body.get("workspace_id"))
        )
        if werr is not None or ws_id is None:
            return werr or JSONResponse({"error": "forbidden"}, status_code=403)
        prompts = body.get("prompts")
        if not isinstance(prompts, list) or not prompts or len(prompts) > 50:
            return JSONResponse({"error": "prompts must be a non-empty list of at most 50 items"}, status_code=400)
        avail = body.get("available_models")
        if avail is not None and not isinstance(avail, list):
            return JSONResponse({"error": "available_models must be a list"}, status_code=400)
        seed_raw = body.get("seed", 42)
        if isinstance(seed_raw, bool) or not isinstance(seed_raw, int):
            return JSONResponse({"error": "seed must be an integer"}, status_code=400)

        def _run_sim() -> dict[str, Any]:
            from openprogram.models.providers.streaming.bandit_router import (
                get_bandit_model_router,
                make_policy_override,
            )
            from openprogram.models.providers.streaming.budget import QuotaExceeded, enforce_org_model_policy

            pol_override = None
            if body.get("policy") is not None:
                if not isinstance(body["policy"], dict):
                    raise ValueError("policy must be an object")
                pol_override = make_policy_override(ws_id, body["policy"])

            actor_org = actor.get("org_id") if isinstance(actor, dict) and isinstance(actor.get("org_id"), str) else None

            def _allow_sim(model_id: str) -> bool:
                try:
                    enforce_org_model_policy(model_id, org_id=actor_org, workspace_id=ws_id)
                    return True
                except QuotaExceeded:
                    return False

            return get_bandit_model_router().simulate(
                ws_id,
                prompts,
                policy_override=pol_override,
                available_models=avail,
                allow_model_fn=_allow_sim,
                seed=seed_raw,
            )

        try:
            report = await asyncio.to_thread(_run_sim)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(report)
