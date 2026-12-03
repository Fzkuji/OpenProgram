"""What an agent may ask the gateway about OpenProgram: quotas, accounts, usage, routes, its status line.

After yetone/magpie's ``/v1/magpie/…`` routes (``internal/gateway/gateway.go``
``routes``; MIT License, Copyright (c) yetone), served under the gateway's
OpenAI base as ``/v1/openprogram/…``:

  GET  /gateway/openai/v1/openprogram/quotas                every account's quota cards (?kept=1: as last
                                                            read, no vendor asked) and the search key's
  GET  /gateway/openai/v1/openprogram/quotas/history        each window over time (?days=, ?provider=, ?user=)
  GET  /gateway/openai/v1/openprogram/accounts              every account and key (?provider=, ?models=1|full)
  GET  /gateway/openai/v1/openprogram/usage                 the usage ledger summed (?period=today|7d|30d|all)
  GET  /gateway/openai/v1/openprogram/usage/requests        its calls a page at a time, or as a feed (?cursor=)
  POST /gateway/openai/v1/openprogram/usage/requests        calls an agent made itself, reported
  GET  /gateway/openai/v1/openprogram/route                 a session's latest route (?session=, ?after=, ?wait=)
  GET  /gateway/openai/v1/openprogram/route-events/snapshot the requests going now, and a cursor
  GET  /gateway/openai/v1/openprogram/route-events          each change after it, as server-sent events
  GET|POST /gateway/openai/v1/openprogram/statusline        Claude Code's status line (?session=, ?only=,
                                                            ?format=json; POST: Claude Code's JSON)
  GET  /gateway/openai/v1/openprogram/trace                 the routing trace (?after=, ?wait=1), this
                                                            computer alone

and the owner's settings of what the gateway does with an agent's turn:

  GET|PUT /api/gateway/agent-accounts                       the credential of a provider each agent is
                                                            set to use (agent_accounts.py)
  GET|PUT /api/gateway/model-upstreams                      a model's one upstream at OpenRouter
  GET  /api/gateway/model-upstreams/endpoints?model=        the upstreams OpenRouter serves it from
                                                            (openrouter_upstream.py)

They take what every ``/gateway/`` route takes (``owner_auth.py``): the
gateway key, an agent's own key, the owner token. No key is held to some
accounts here, so each is told all of it (``models/gateway/status.py``).
The trace names accounts, so it answers a request made on this computer
alone, as magpie's does. See ``openprogram/models/gateway/status.py`` and
``trace.py``.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, Optional

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

BASE = "/gateway/openai/v1/openprogram"
#: How long a quota read that asks the vendors may take before the kept values are told (magpie: 12 s).
QUOTA_WAIT = 12.0
#: How often an idle route-events stream is sent a heartbeat (magpie ``routeEventsBeat``).
BEAT = 15.0
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "invalid_request_error", "code": code}},
                        status_code=status)


def _local(request: Request) -> bool:
    """A request made on this computer: from loopback, through no proxy."""
    host = getattr(request.client, "host", "") if request.client else ""
    forwarded = any(request.headers.get(h) for h in ("x-forwarded-for", "forwarded", "x-real-ip"))
    return host in _LOOPBACK and not forwarded


def _only(request: Request) -> list[str]:
    names: list[str] = []
    for value in request.query_params.getlist("only"):
        names += [n.strip() for n in value.split(",") if n.strip()]
    return names


def _frame(event: str, data: Any, ident: str = "") -> str:
    head = f"id: {ident}\n" if ident else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def event_stream(gone: Callable[[], Awaitable[bool]], cursor: str, first: list[dict[str, Any]]):
    """The route-events feed after ``cursor`` as server-sent events (magpie
    ``routeEvents``): each change with its cursor as its id, a heartbeat each
    :data:`BEAT` idle, and a ``reset`` when the reader fell too far behind; it
    ends when the reader goes."""
    from openprogram.models.gateway import trace
    pending: Optional[list[dict[str, Any]]] = first
    while True:
        for event in pending or []:
            yield _frame("route", event, event["cursor"])
            cursor = event["cursor"]
        if await gone():
            return
        seq = trace.default.seq
        pending = trace.default.activity_after(cursor)
        if pending is None:
            yield _frame("reset", {"error": "snapshot_required", "snapshot": BASE + "/route-events/snapshot"})
            return
        if pending:
            continue
        if not await trace.default.wait(BEAT, seq):
            yield _frame("heartbeat", {})


async def _json_object(request: Request) -> Optional[dict[str, Any]]:
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def register(app) -> None:
    from openprogram.models.gateway import status, trace

    trace.install()

    @app.get(BASE + "/quotas")
    async def gateway_status_quotas(request: Request):
        kept = request.query_params.get("kept") == "1"
        if kept:
            return JSONResponse(await asyncio.to_thread(status.quotas, kept=True))
        try:
            answer = await asyncio.wait_for(asyncio.to_thread(status.quotas), QUOTA_WAIT)
        except asyncio.TimeoutError:
            # the vendors took too long: what was last read, with no wait
            answer = await asyncio.to_thread(status.quotas, kept=True)
        return JSONResponse(answer)

    @app.get(BASE + "/quotas/history")
    def gateway_status_quota_history(request: Request):
        q = request.query_params
        return JSONResponse({"object": "list", "data": status.quota_history(q.get("days"), q.get("provider") or "",
                                                                             q.get("user") or "")})

    @app.get(BASE + "/accounts")
    def gateway_status_accounts(request: Request):
        q = request.query_params
        return JSONResponse({"object": "list", "data": status.accounts(q.get("provider") or "",
                                                                       q.get("models") or "")})

    @app.get(BASE + "/usage")
    def gateway_status_usage(request: Request):
        return JSONResponse(status.usage_summary(request.query_params.get("period") or ""))

    @app.get(BASE + "/usage/requests")
    def gateway_status_usage_requests(request: Request):
        try:
            return JSONResponse(status.usage_requests(dict(request.query_params)))
        except status.StatusError as error:
            return JSONResponse(error.body(), status_code=error.status)

    @app.post(BASE + "/usage/requests")
    async def gateway_status_usage_ingest(request: Request):
        kind = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if kind != "application/json":
            return _error(415, "unsupported_media_type", "send the records as JSON, with Content-Type: "
                                                         "application/json")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > status.INGEST_MAX_BODY:
                return _error(413, "too_large", f"the body is over {status.INGEST_MAX_BODY} bytes: send at most "
                                                f"{status.INGEST_MAX_RECORDS} records a post")
        try:
            return JSONResponse(await asyncio.to_thread(status.ingest, bytes(body)))
        except status.StatusError as error:
            return JSONResponse(error.body(), status_code=error.status)

    @app.get(BASE + "/route")
    async def gateway_status_route(request: Request):
        q = request.query_params
        session = (q.get("session") or "").strip()[:128] or trace.session_of(request.headers)
        if not session:
            return _error(400, "no_session", "name the session: ?session=<id> or the "
                                             f"{trace.SESSION_HEADER} header")
        try:
            after = int(q.get("after") or 0)
        except ValueError:
            after = 0
        try:
            wait = float(q.get("wait") or 0)
        except ValueError:
            wait = 0.0
        seq, route = await trace.default.session_latest(session, after, wait)
        return JSONResponse({"session": session, "seq": seq, "route": route})

    @app.get(BASE + "/route-events/snapshot")
    def gateway_status_route_snapshot():
        cursor, routes = trace.default.activity_snapshot()
        return JSONResponse({"cursor": cursor, "active": len(routes), "routes": routes},
                            headers={"Cache-Control": "no-store"})

    @app.get(BASE + "/route-events")
    async def gateway_status_route_events(request: Request):
        cursor = request.headers.get("last-event-id") or request.query_params.get("after") or ""
        first = trace.default.activity_after(cursor)
        if first is None:
            return JSONResponse({"error": "snapshot_required", "snapshot": BASE + "/route-events/snapshot"},
                                status_code=409)

        return StreamingResponse(event_stream(request.is_disconnected, cursor, first), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.api_route(BASE + "/statusline", methods=["GET", "POST"])
    async def gateway_status_statusline(request: Request):
        from openprogram.models.gateway.agents.claude_statusline import session_model
        session = (request.query_params.get("session") or "").strip()
        asked = ""
        if request.method == "POST":
            # Claude Code's JSON, as the command's stdin; one that isn't JSON
            # only leaves the session out
            raw = (await request.body())[: 1 << 20].decode("utf-8", "replace")
            try:
                data = json.loads(raw) if raw.strip() else {}
            except ValueError:
                data = {}
            if isinstance(data, dict) and not session:
                session = str(data.get("session_id") or "").strip()
            asked = session_model(raw)
        session = session[:128]
        model = ""
        if session:
            _, route = trace.default.latest(session)
            if route is not None:
                told = trace.session_route(route)
                model = told.get("model") or told.get("asked") or ""
        # the model Claude Code says the session is on, as the status line script reads it
        made = await asyncio.to_thread(status.statusline, model or asked, _only(request))
        headers = {"Cache-Control": "no-store"}
        if request.query_params.get("format") == "json":
            return JSONResponse(made, headers=headers)
        return PlainTextResponse(made["text"] + "\n", headers=headers)

    # The owner's settings (/api/: the owner's session alone, owner_auth.py)

    @app.get("/api/gateway/agent-accounts")
    def gateway_agent_accounts(provider: str = ""):
        from openprogram.models.gateway import agent_accounts
        if provider:
            return {"provider": provider, "agents": agent_accounts.picks(provider)}
        from openprogram.models.providers.settings.config_read import read_providers_config
        return {"providers": {pid: agent_accounts.picks(pid) for pid in read_providers_config()
                              if agent_accounts.picks(pid)}}

    @app.put("/api/gateway/agent-accounts")
    async def gateway_agent_accounts_put(request: Request):
        """``{"provider", "agent", "account"}``: the credential (its id, label
        or email) ``agent`` uses of ``provider``; ``""`` or null for every one."""
        from openprogram.models.gateway import agent_accounts
        body = await _json_object(request)
        if body is None:
            return _error(400, "invalid_request", "send {provider, agent, account} as a JSON object")
        try:
            kept = await asyncio.to_thread(agent_accounts.set_agent_account, str(body.get("provider") or ""),
                                           str(body.get("agent") or ""), str(body.get("account") or ""))
        except agent_accounts.AgentAccountError as exc:
            return _error(400, "invalid_request", str(exc))
        return {"provider": body.get("provider"), "agents": kept}

    @app.get("/api/gateway/model-upstreams")
    def gateway_model_upstreams(provider: str = ""):
        from openprogram.models.gateway import openrouter_upstream
        from openprogram.models.providers.settings.config_read import read_providers_config
        pids = [provider] if provider else list(read_providers_config())
        return {"upstreams": {pid: openrouter_upstream.upstreams(pid) for pid in pids
                              if openrouter_upstream.upstreams(pid)}}

    @app.put("/api/gateway/model-upstreams")
    async def gateway_model_upstreams_put(request: Request):
        """``{"model": "provider/model", "upstream": slug}``; ``""`` or null
        gives the model OpenRouter's own choice back."""
        from openprogram.models.gateway import openrouter_upstream
        body = await _json_object(request)
        if body is None:
            return _error(400, "invalid_request", "send {model, upstream} as a JSON object")
        try:
            kept = await asyncio.to_thread(openrouter_upstream.set_model_upstream, str(body.get("model") or ""),
                                           body.get("upstream"))
        except openrouter_upstream.UpstreamError as exc:
            return _error(400, "invalid_request", str(exc))
        return {"model": body.get("model"), "upstreams": kept}

    @app.get("/api/gateway/model-upstreams/endpoints")
    async def gateway_model_upstream_endpoints(model: str = ""):
        from openprogram.models.gateway import openrouter_upstream
        try:
            found = await asyncio.to_thread(openrouter_upstream.endpoints, model)
        except openrouter_upstream.UpstreamError as exc:
            return _error(400, "invalid_request", str(exc))
        return {"model": model, "upstream": openrouter_upstream.model_upstream(*model.split("/", 1))
                if "/" in model else "", "endpoints": found}

    @app.get(BASE + "/trace")
    async def gateway_status_trace(request: Request):
        if not _local(request):
            return _error(403, "forbidden", "OpenProgram's routing is told to this computer alone")
        try:
            after = int(request.query_params.get("after") or 0)
        except ValueError:
            after = 0
        answer = trace.state(after)
        if request.query_params.get("wait") and not answer["routes"]:
            deadline = time.monotonic() + trace.TRACE_WAIT
            while not answer["routes"] and time.monotonic() < deadline:
                if await trace.default.wait(deadline - time.monotonic(), answer["seq"]):
                    # a request's way is told in a burst: gathered a moment
                    await asyncio.sleep(0.25)
                answer = trace.state(after)
        return JSONResponse(answer)
