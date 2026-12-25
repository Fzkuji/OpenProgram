"""Model gateway routes: outside agents call OpenProgram's models in their own protocol.

  POST /gateway/anthropic/v1/messages               Anthropic Messages (Claude Code)
  POST /gateway/anthropic/v1/messages/count_tokens  local estimate
  GET  /gateway/anthropic/v1/models[/{id}]          the enabled models
  POST /gateway/openai/v1/responses                 OpenAI Responses (Codex)
  WS   /gateway/openai/v1/responses                 the same over a WebSocket
  POST /gateway/openai/v1/responses/compact         the provider's own compaction
  POST /gateway/openai/v1/chat/completions          OpenAI Chat Completions
  GET  /gateway/openai/v1/models[/{id}]             the enabled models, with metadata
                                                    (?format=opencode/opencode2: OpenCode's plugin;
                                                    ?kind=image,video,embedding,rerank,all: those too)
  POST /gateway/openai/v1/images/generations|edits  images, on the provider's images API or its chat
  POST /gateway/openai/v1/embeddings|rerank         the provider's own, passed through
  POST /gateway/openai/v1/systemone                 System One, on the providers' decision models (systemone.py)
  POST /gateway/openai/v1/decisions                 OpenAI's Decisions API, System One's models translated (decisions.py)
  WS   /gateway/openai/v1/realtime?model=           OpenAI's Realtime API, passed on to the provider (realtime.py)
  *    /gateway/openai/v1/openprogram/native/{provider}/{path}  the provider's own API with its key (native.py)
  GET  /gateway/openai/v1/openprogram/quotas|accounts|usage|route|statusline|trace|…  what an agent may ask
                                                    of OpenProgram itself (gateway_status.py)
  POST /gateway/openai/v1/videos                    OpenAI's Videos API, at each vendor's own
  GET  /gateway/openai/v1/videos/{id}[/content]
  POST /gateway/openai/v1/audio/speech              speech, the provider's own
  POST /gateway/openai/v1/audio/transcriptions|translations
  GET  /gateway/openai/v1                           what the gateway serves (?self=: proof it is this one)
  GET  /gateway/muse-code/models                    Muse Code's model list (asked at /muse-code/models)
  GET  /gateway/gemini/v1beta/models                Google's Gemini API (Gemini CLI)
  POST /gateway/gemini/v1beta/models/{model}:{method}
  GET  /gateway/ollama/api/version|tags             the Ollama API (VS Code's Copilot)
  POST /gateway/ollama/api/show|chat|generate
  POST /gateway/ollama/v1/chat/completions
  POST /gateway/mcp/openprogram/{server}            OpenProgram's own MCP servers (mcp_serve.py)
  GET  /gateway/openai/v1/openprogram/mcp           those servers, and the signed-in ones lent (own_servers.py)
  GET|POST /gateway/artifacts/{id}[@{n}]/…          an artifact's page in its viewer's shell, its files, assets and
                                                    runtime calls (artifact_page.py; a browser on this computer, no
                                                    key; a paired device with its key reads the page alone)
  WS   /gateway/artifacts/{id}[@{n}]/_api/live      the page's room (artifact_room.py)
  GET|POST|DELETE /gateway/mcp/{name}               an MCP server OpenProgram signed in to, with its token
  POST /gateway/claude-plan/mcp/{token}             a Claude plan run's call of the caller's tool (claude_plan.py)
  GET|POST /gateway/backend-api/codex/…             Codex beside its ChatGPT sign-in, its own path key alone:
  WS   /gateway/backend-api/codex/responses         OpenProgram's models served, ChatGPT's own passed on to
                                                    OpenAI on Codex's accounts in turn, /models both (codex_beside.py)

``/gateway/agent/<id>/…`` serves the same routes for an agent named by its
address, and ``/gateway/agent/<id>.<mac>/…`` for one whose own key is in its
address (``attribution.py``). Claude Science is listed and served models as
``science.py`` says, Claude Desktop as ``desktop.py`` does, Claude Code's
Gateway Model Discovery by its aliases (``model_information.py``). Image,
embedding and rerank models are served as ``media.py`` says, videos as
``videos.py``, speech and transcription as ``audio.py``; a Responses request
naming a ``previous_response_id`` is given its conversation
(``prev_response.py``); a Claude Code clone is named by its prompt
(``attribution.with_clone``); each list an agent reads is its Models picks
(``model_information.shown_rows``). A path
none of these is is answered 404 in the protocol's shape, naming what the
gateway serves (magpie ``gateway.go``). The owner-auth middleware lets ``/gateway/``
requests in with the gateway key, an agent's own key or the owner token
(``owner_auth.py``). Nothing the client sends beyond the body (its key, its
``anthropic-beta`` flags) reaches the provider, but for a turn of Codex on
one of ChatGPT's own models beside its sign-in, which goes on to OpenAI as
Codex sent it, on the sign-in of Codex's own ``auth.json``. A Messages turn
of Claude Code beside its Claude plan sign-in on one of Anthropic's own
models is answered by running the user's own ``claude`` on the sign-in it
keeps itself, never relayed (``claude_plan.py``). The existing
``/v1/chat/completions`` (an OpenProgram Agent as a model,
``openai_compatible.py``) is a different endpoint and is unchanged. See
``openprogram/models/gateway``.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import Request, WebSocket
from fastapi.responses import JSONResponse, Response, StreamingResponse

from openprogram.host._platform.lean_imports import on_use

# Few agents ask for these, so the Worker does not load them to open its port.
audio = on_use("openprogram.models.gateway.audio")
media = on_use("openprogram.models.gateway.media")
videos = on_use("openprogram.models.gateway.videos")
openmausbot = on_use("openprogram.models.gateway.agents.openmausbot")

_log = logging.getLogger(__name__)

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _agent(request: Any, protocol: str) -> str:
    """The agent a request is of, and the rest of the request held to the
    credentials it is set to use (``agent_accounts.hold_request``, magpie
    ``agentHeld``): what it asks, streams and starts, never held as
    OpenProgram's own."""
    from openprogram.models.gateway.agent_accounts import hold_request
    from openprogram.models.gateway.attribution import agent_of
    return hold_request(agent_of(request, protocol))


async def _body(request: Request) -> Any:
    from openprogram.models.gateway.conversion import GatewayError
    try:
        body = json.loads(await request.body() or b"null")
    except ValueError as exc:
        raise GatewayError(400, "invalid_request", f"the request body is not JSON: {exc}") from exc
    if isinstance(body, dict):
        # the model a held turn asked for, on the route that shows it (unrouted.py)
        from openprogram.models.gateway.unrouted import note_asked
        note_asked(body.get("model") if isinstance(body.get("model"), str) else "")
    return body


async def _watched(request: Any, protocol: str, handler) -> Any:
    """``handler()``, a turn watched until its route begins: shown on the
    trace once held, answered with the protocol's error once held too long
    (``models/gateway/unrouted.py``)."""
    from openprogram.models.gateway import unrouted
    from openprogram.models.gateway.conversion import GatewayError
    return await unrouted.watch(request, _agent(request, protocol), handler,
                                lambda status, message: _error(protocol if protocol in ("anthropic", "gemini")
                                                               else "openai",
                                                               GatewayError(status, "timeout", message)))


def _side(request: Any, agent: str, asked: Any, kind: str):
    """A side request's route (an image, an embedding, a video…), and the
    agent's own credentials held (``trace.side``, ``agent_accounts.hold``)."""
    from contextlib import ExitStack

    from openprogram.models.gateway import agent_accounts, trace
    stack = ExitStack()
    stack.enter_context(trace.side(request.headers, agent, asked, kind))
    stack.enter_context(agent_accounts.hold(agent))
    return stack


def _error(protocol: str, error) -> JSONResponse:
    if protocol == "anthropic":
        from openprogram.models.gateway.messages import error_body
    elif protocol == "gemini":
        from openprogram.models.gateway.gemini import error_body
    elif protocol == "ollama":
        from openprogram.models.gateway.ollama import error_body
    else:
        from openprogram.models.gateway.responses import error_body
    status = error.status if 400 <= error.status < 600 else 500
    return JSONResponse(error_body(error), status_code=status)


def _web_search(query: str) -> tuple[str, list[dict[str, Any]]]:
    """A search for the gateway's Messages web search: OpenProgram's own web
    search tool, its saved default backend first."""
    from openprogram.programs.tools.web.web_search.web_search import search
    text, results = search(query)
    return text, [{"title": hit.title, "url": hit.url, "page_age": (hit.extras or {}).get("published") or None}
                  for hit in results]


def _anthropic_model(entry: dict[str, Any]) -> dict[str, Any]:
    return {**entry, "type": "model", "created_at": "2025-01-01T00:00:00Z"}


def register(app) -> None:
    from openprogram.models.gateway import (
        agy_subagent,
        chat_completions,
        claude_subagent,
        compact,
        desktop,
        gemini,
        messages,
        model_information,
        ollama,
        prev_response,
        responses,
        responses_ws,
        science,
        self_proof,
        web_search,
    )
    from openprogram.models.gateway.claude_plan import plan as claude_plan, warm as claude_plan_warm
    from openprogram.models.gateway.codex import app as codex_app, beside as codex_beside
    from openprogram.models.gateway.attribution import with_clone
    from openprogram.models.gateway.conversion import GatewayError, level_in
    from openprogram.models.gateway.masking import decoded, masked
    from openprogram.models.gateway.stream import UpstreamCall

    # the Claude plan's windows started as they reset, where a row asks (claude_plan_warm.py)
    claude_plan_warm.start()

    # …/openprogram/quotas, accounts, usage, route, statusline, trace: before
    # the catch-all below (gateway_status.py)
    from openprogram.interfaces.server.routes import gateway_status
    from openprogram.models.gateway import trace as gateway_trace
    gateway_status.register(app)

    async def _open(request: Request, protocol: str, model, context, options, *,
                    level_asked: bool = False) -> UpstreamCall:
        # DeepSeek Harness's compactions go on the model picked for them
        from openprogram.models.gateway.dsh_compact import compact_to
        agent = _agent(request, protocol)
        # Codex's requests in flight, for the Codex app's restarts (codex_app.note_request)
        end = codex_app.note_request(agent)
        try:
            moved = compact_to(agent, request.headers, context, model)
            # masked before it is routed, with request redaction on (masking.py)
            context, vault = await masked(context, agent)
            # each request's way kept in the routing trace (trace.py)
            call = await gateway_trace.open_traced(request.headers, agent, moved, options, lambda: UpstreamCall.open(
                moved, context, options, harness=agent, level_asked=level_asked, vault=vault))
        except BaseException:
            end()
            raise
        closing = call.close

        async def close() -> None:
            try:
                await closing()
            finally:
                end()
        call.close = close
        return call

    async def chat(request: Request, protocol: str):
        body = await _body(request)
        model, context, options, stream, include_usage = chat_completions.parse_request(body)
        call = await _open(request, protocol, model, context, options,
                           level_asked=level_in(body.get("model")))
        if stream:
            return StreamingResponse(chat_completions.stream_events(call, include_usage),
                                     media_type="text/event-stream", headers=_SSE_HEADERS)
        return JSONResponse(chat_completions.completion_body(model, await call.final()))

    # Anthropic

    web_search.provide(_web_search)

    @app.post("/gateway/anthropic/v1/messages")
    async def gateway_messages(request: Request):
        return await _watched(request, "anthropic", lambda: serve_messages(request))

    async def serve_messages(request: Request):
        # Claude Code beside its Claude plan sign-in: errors told so it never
        # takes one for its sign-in refused (claude_plan.py)
        signed = claude_plan.caller(request) and claude_plan.is_sign_in(request.headers)
        provider = ""
        try:
            body = await _body(request)
            # a Claude Code clone (omp) is named by its own prompt
            with_clone(request, body)
            agent = _agent(request, "anthropic")
            if agent == science.SCIENCE_ID:
                body = science.request_body(body)
            elif agent == desktop.AGENT:
                body = desktop.shape(body, request.headers)
            elif agent == "claude_code" or openmausbot.claude_code_inside(request.headers, agent):
                # Claude Code, or Claude Code an app runs as its engine under its own key
                body = claude_subagent.move(body, request.headers)
            # one of Anthropic's own models: answered by the user's own
            # claude, on the sign-in it keeps itself
            plan = claude_plan.model_for(request, request.headers, body) if signed else None
            model, context, options, stream = messages.parse_request(body, model=plan)
            provider = model.provider
            level = level_in(body.get("model"))
            # the model's web_search and advisor calls answered by OpenProgram
            # where its provider can't run them (web_search.py, advisor.py)
            call = await messages.open_call(
                body, model, context, options,
                lambda ctx: _open(request, "anthropic", model, ctx, options, level_asked=level), harness=agent)
            if stream:
                events = messages.stream_events(call)
                if signed:
                    events = claude_plan.kept_stream(events)
                return StreamingResponse(events, media_type="text/event-stream", headers=_SSE_HEADERS)
            return JSONResponse(messages.message_body(model, await call.final()))
        except GatewayError as error:
            # a spent plan window: the countdown to its reset on the error's
            # own line, as Claude Code shows the text alone (status.py)
            from openprogram.models.gateway.status import with_reset_hint
            error = with_reset_hint(error, provider)
            return _error("anthropic", claude_plan.told(error) if signed else error)

    @app.post("/gateway/claude-plan/mcp/{token}")
    async def gateway_claude_plan_mcp(request: Request, token: str):
        """A Claude plan run's call of the caller's tool, held until the
        caller's next request brings its result (claude_plan.mcp_call)."""
        if not claude_plan.caller(request):
            return JSONResponse({"error": "not found"}, status_code=404)
        status, answer = await claude_plan.mcp_call(token, await request.body())
        return JSONResponse(answer, status_code=status)

    @app.post("/gateway/anthropic/v1/messages/count_tokens")
    async def gateway_count_tokens(request: Request):
        try:
            return JSONResponse(messages.count_tokens(await _body(request)))
        except GatewayError as error:
            return _error("anthropic", error)

    @app.get("/gateway/anthropic/v1/models")
    def gateway_anthropic_models(request: Request):
        agent = _agent(request, "anthropic")
        if agent == science.SCIENCE_ID:
            return JSONResponse(science.models_list())
        if agent == desktop.AGENT:
            data = desktop.listing(request.headers.get("user-agent") or "")
            return JSONResponse({"data": [_anthropic_model(m) for m in data], "has_more": False,
                                 "first_id": data[0]["id"] if data else None,
                                 "last_id": data[-1]["id"] if data else None})
        # Claude Code's Gateway Model Discovery: each model by an id its picker keeps
        listed = model_information.models_list(agent, discovers=model_information.claude_code_discovers(request.headers))
        return JSONResponse({"data": [_anthropic_model(m) for m in listed["data"]], "has_more": False,
                             "first_id": listed.get("first_id"), "last_id": listed.get("last_id")})

    @app.get("/gateway/anthropic/v1/models/{model_id:path}")
    def gateway_anthropic_model(model_id: str, request: Request):
        agent = _agent(request, "anthropic")
        if agent == science.SCIENCE_ID:
            found = science.find_model(model_id)
        elif agent == desktop.AGENT:
            found = model_information.find_model(desktop.catalog_id(model_id).removesuffix("[1m]"))
        else:
            found = model_information.find_model(model_id)
        if found is None:
            return _error("anthropic", GatewayError(404, "not_found", f"model {model_id!r} is not set up in OpenProgram"))
        return JSONResponse(_anthropic_model(found))

    # OpenAI

    @app.get("/gateway/openai/v1")
    def gateway_openai_info(request: Request):
        # ?self=<nonce>: the gateway proves it is this OpenProgram (self_proof.py)
        return JSONResponse(self_proof.answer(model_information.info(), request.query_params.get(self_proof.PARAM)))

    @app.post("/gateway/openai/v1/responses")
    async def gateway_responses(request: Request):
        async def serve():
            try:
                return await serve_responses(request, await _body(request))
            except GatewayError as error:
                return _error("openai", error)
        return await _watched(request, "openai-responses", serve)

    async def serve_responses(request: Request, raw: Any):
        # Codex's turn, which an image its tool draws names (drawing_route.py)
        gateway_trace.note_turn(gateway_trace.codex_turn_of(request.headers, raw))
        # a previous_response_id is given the conversation it ended
        body, keep = prev_response.take(raw, prev_response.scope_of(request))
        parsed = responses.parse_request(body)
        level = level_in(body.get("model"))
        # a web search the model's provider can't run is OpenProgram's own
        call = await responses.open_call(parsed, lambda ctx: _open(
            request, "openai-responses", parsed.model, ctx, parsed.options, level_asked=level))
        if parsed.stream:
            events = responses.stream_events(call, parsed)
            if keep is not None:
                events = prev_response.kept_stream(events, keep)
            return StreamingResponse(events, media_type="text/event-stream", headers=_SSE_HEADERS)
        reply = responses.response_body(parsed, await call.final())
        if keep is not None:
            keep(reply)
        return JSONResponse(reply)

    @app.websocket("/gateway/openai/v1/responses")
    async def gateway_responses_socket(websocket: WebSocket):
        await responses_ws.serve(websocket, _agent(websocket, "openai-responses"))

    async def serve_compact(request: Request, raw: Any):
        agent = _agent(request, "openai-responses")
        end = codex_app.note_request(agent)
        try:
            body, _ = prev_response.take(raw, prev_response.scope_of(request))
            status, payload = await compact.compact(body, harness=agent)
            return JSONResponse(payload, status_code=status)
        finally:
            end()

    @app.post("/gateway/openai/v1/responses/compact")
    async def gateway_responses_compact(request: Request):
        try:
            return await serve_compact(request, await _body(request))
        except GatewayError as error:
            return _error("openai", error)

    # Codex beside its ChatGPT sign-in (codex_beside.py, magpie CodexPath):
    # OpenProgram's models served here, ChatGPT's own passed on to OpenAI on
    # Codex's ChatGPT accounts in turn, the model list both. Only Codex's own
    # path key reaches it: no other key gets the user's ChatGPT accounts.

    def _beside_caller(scope: Any) -> bool:
        from openprogram.models.gateway.attribution import PATH_KEY_STATE
        return (getattr(scope, "scope", scope).get("state") or {}).get(PATH_KEY_STATE) == "codex"

    def _beside_refused() -> JSONResponse:
        return _error("openai", GatewayError(403, "forbidden", "this path serves Codex beside its ChatGPT "
                                                               "sign-in, by its own address alone"))

    def _no_signin() -> JSONResponse:
        return _error("openai", GatewayError(401, "unauthorized", "Codex isn't signed in to ChatGPT"))

    async def _beside_relay(request: Request, rest: str, body: bytes, sign) -> Response:
        upstream = await codex_beside.relay_masked(request.method, rest, request.url.query, request.headers, body, sign)
        kind = upstream.headers.pop("content-type", None)
        return StreamingResponse(upstream.body, status_code=upstream.status, headers=upstream.headers,
                                 media_type=kind)

    @app.api_route("/gateway" + codex_beside.PATH + "/{rest:path}", methods=["GET", "POST"])
    async def gateway_codex_beside(rest: str, request: Request):
        if not _beside_caller(request):
            return _beside_refused()
        return await _watched(request, "openai-responses", lambda: serve_beside(rest, request))

    async def serve_beside(rest: str, request: Request):
        rest = "/" + rest.strip("/")
        sign = codex_beside.signin() or codex_beside.sent_signin(request.headers)
        try:
            if request.method == "GET" and rest == "/models":
                return await beside_models(request, sign)
            body = await request.body()
            if request.method == "POST" and rest in ("/responses", "/responses/compact"):
                try:
                    data = json.loads(decoded(body, request.headers.get("content-encoding") or ""))
                except (ValueError, OSError) as exc:
                    raise GatewayError(400, "invalid_request", f"the request body is not JSON: {exc}") from exc
                model = data.get("model") if isinstance(data, dict) else None
                if codex_beside.ours(model):
                    # one of OpenProgram's models: served as any turn
                    if rest == "/responses":
                        return await serve_responses(request, data)
                    return await serve_compact(request, data)
                # one of ChatGPT's own: on to OpenAI as Codex sent it but for
                # its secrets, on Codex's accounts in turn (codex_beside.relay_masked)
                end = codex_app.note_request("codex")
                try:
                    reply = await _beside_relay(request, rest, body, None)
                except BaseException:
                    end()
                    raise
                inner = reply.body_iterator

                async def ending():
                    try:
                        async for chunk in inner:
                            yield chunk
                    finally:
                        end()
                reply.body_iterator = ending()
                return reply
            if sign is None:
                return _no_signin()
            return await _beside_relay(request, rest, body, sign)
        except GatewayError as error:
            return _error("openai", error)

    async def beside_models(request: Request, sign):
        """ChatGPT's list for Codex's account, OpenProgram's models after it (magpie ``codexModels``)."""
        import asyncio
        from openprogram.models.gateway.conversion import enabled_model_refs
        own, etag, denied = (None, "", None)
        if sign is not None:
            own, etag, denied = await codex_beside.backend_list(sign, request.url.query, request.headers)
        if denied is not None:
            # a sign-in to renew is Codex's to see
            status, data, kind = denied
            return Response(data, status_code=status, media_type=kind)
        home = codex_app.codex_home()
        if own is None:
            own = list(codex_app.cache_entries(home).values())
        version = request.query_params.get("client_version", "")
        rows = model_information.shown_rows("codex", enabled_model_refs())
        extra = await asyncio.to_thread(codex_beside.ours_entries, rows, [version] if version else [], home)
        headers = {"ETag": etag} if etag else {}
        return JSONResponse({"models": codex_beside.merged(own, extra)}, headers=headers)

    @app.websocket("/gateway" + codex_beside.PATH + "/responses")
    async def gateway_codex_beside_socket(websocket: WebSocket):
        if not _beside_caller(websocket):
            await websocket.close(code=1008)
            return
        headers = dict(websocket.headers)

        async def relay(body: dict[str, Any]):
            # a turn on one of ChatGPT's own models goes on as Codex's POST would
            send = {**headers, "content-type": "application/json", "accept": "text/event-stream"}
            return await codex_beside.relay_masked("POST", "/responses", "", send, json.dumps(body).encode("utf-8"))
        await responses_ws.serve(websocket, "codex", relay=relay)

    @app.post("/gateway/openai/v1/chat/completions")
    async def gateway_chat_completions(request: Request):
        async def serve():
            try:
                return await chat(request, "openai-chat")
            except GatewayError as error:
                return _error("openai", error)
        return await _watched(request, "openai-chat", serve)

    @app.get("/gateway/openai/v1/models")
    def gateway_openai_models(request: Request, format: str = ""):
        agent = _agent(request, "openai-chat")
        if format in ("opencode", "opencode2"):
            # the model list OpenCode's plugin fetches as OpenCode starts
            # (magpie gateway/opencode_models.go): {"models": [{"id", "entry"}]},
            # each model's variants on the protocol ?api= names
            from openprogram.models.gateway.agents.opencode_format import served_models
            from openprogram.models.gateway.conversion import enabled_model_refs
            rows = model_information.shown_rows(agent, enabled_model_refs())
            return JSONResponse({"models": served_models(rows, format == "opencode2",
                                                         request.query_params.get("api", ""))},
                                headers={"Cache-Control": "no-store"})
        if format == model_information.ANTIGRAVITY_FORMAT:
            return JSONResponse(model_information.antigravity_list(agent=agent))
        try:
            kinds = _kinds(request, agent, format)
        except GatewayError as error:
            return _error("openai", error)
        return JSONResponse(model_information.models_list(agent, kinds=kinds))

    def _kinds(request: Request, agent: str, format: str) -> set[str]:
        asked = request.query_params.getlist("kind")
        return media.list_kinds(asked if "kind" in request.query_params else None,
                                cherry=media.cherry_studio(agent, request.headers.get("user-agent") or ""),
                                text_format=format == "text")

    async def _form(request: Request) -> tuple[dict[str, Any], list[tuple[str, tuple[str, bytes, str]]], bool]:
        """A body's fields and a form's uploads, and whether it was a form."""
        if not (request.headers.get("content-type") or "").startswith("multipart/form-data"):
            fields = await _body(request)
            if not isinstance(fields, dict):
                raise GatewayError(400, "invalid_request", "the body isn't a JSON object")
            return fields, [], False
        fields: dict[str, Any] = {}
        files: list[tuple[str, tuple[str, bytes, str]]] = []
        for name, value in (await request.form()).multi_items():
            if isinstance(value, str):
                fields[name] = value
            else:
                files.append((name, (value.filename or name, await value.read(),
                                     value.content_type or "application/octet-stream")))
        return fields, files, True

    def _drawn(request: Request, agent: str, fields: Any) -> Any:
        # Codex's image tool: on the provider that served its turn (drawing_route.py)
        from openprogram.models.gateway.drawing_route import drawing_model
        if isinstance(fields, dict):
            fields["model"] = drawing_model(agent, request.headers, fields.get("model"))
        return fields

    @app.post("/gateway/openai/v1/images/generations")
    async def gateway_images(request: Request):
        try:
            agent = _agent(request, "openai-images")
            body = _drawn(request, agent, await _body(request))
            with _side(request, agent, body.get("model") if isinstance(body, dict) else "", "image"):
                return JSONResponse(await media.draw(body, harness=agent))
        except GatewayError as error:
            return _error("openai", error)

    @app.post("/gateway/openai/v1/images/edits")
    async def gateway_image_edits(request: Request):
        try:
            fields, files, form = await _form(request)
            pictures = mask = None
            if form:
                pictures = [{"mime": f[2] or "image/png", "data": f[1]} for name, f in files
                            if name in ("image", "image[]")]
                masks = [{"mime": f[2] or "image/png", "data": f[1]} for name, f in files if name == "mask"]
                mask = masks[0] if masks else None
                if "n" in fields:
                    fields["n"] = fields["n"].strip()
            agent = _agent(request, "openai-images")
            fields = _drawn(request, agent, fields)
            with _side(request, agent, fields.get("model"), "image"):
                return JSONResponse(await media.draw(fields, harness=agent, pictures=pictures, mask=mask))
        except GatewayError as error:
            return _error("openai", error)

    async def retrieve(request: Request, kind: str):
        try:
            agent = _agent(request, "openai-" + kind)
            body = await _body(request)
            with _side(request, agent, body.get("model") if isinstance(body, dict) else "", kind):
                status, answer = await media.retrieve(body, kind, harness=agent)
            return Response(answer, status_code=status, media_type="application/json")
        except GatewayError as error:
            return _error("openai", error)

    @app.post("/gateway/openai/v1/embeddings")
    async def gateway_embeddings(request: Request):
        return await retrieve(request, "embedding")

    @app.post("/gateway/openai/v1/rerank")
    async def gateway_rerank(request: Request):
        return await retrieve(request, "rerank")

    @app.post("/gateway/openai/v1/systemone")
    async def gateway_systemone(request: Request):
        # a decision model's typed answers (magpie serveSystemOne)
        from openprogram.models.gateway import systemone
        try:
            status, answer = await systemone.serve(await request.body(),
                                                   harness=_agent(request, "openai-systemone"))
            return Response(answer, status_code=status, media_type="application/json")
        except GatewayError as error:
            return _error("openai", error)

    @app.post("/gateway/openai/v1/decisions")
    async def gateway_decisions(request: Request):
        # OpenAI's Decisions API, or System One's models translated (magpie decide)
        from openprogram.models.gateway import decisions
        try:
            status, answer = await decisions.serve(await request.body(),
                                                   harness=_agent(request, "openai-decisions"))
            return Response(answer, status_code=status, media_type="application/json")
        except GatewayError as error:
            return _error("openai", error)

    @app.get("/gateway/openai/v1/realtime")
    def gateway_realtime_plain():
        return Response(json.dumps({"error": {
            "message": "the Realtime API is a WebSocket: open GET /v1/realtime?model=<provider>/<model> with "
                       "Upgrade: websocket", "type": "invalid_request_error", "param": None,
            "code": "upgrade_required"}}), status_code=426, media_type="application/json",
            headers={"Upgrade": "websocket"})

    @app.websocket("/gateway/openai/v1/realtime")
    async def gateway_realtime(websocket: WebSocket):
        # OpenAI's Realtime API, passed on to the model's provider (magpie realtime)
        from openprogram.models.gateway import realtime
        await realtime.serve(websocket, _agent(websocket, "openai-realtime"))

    @app.api_route("/gateway/openai/v1/openprogram/native/{provider}/{rest:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def gateway_native(provider: str, rest: str, request: Request):
        # a provider's own API, with OpenProgram's key for it (magpie native)
        from openprogram.models.gateway import native
        try:
            raw = (request.scope.get("raw_path") or b"").decode("latin-1")
            body = b"" if request.method == "GET" else await request.body()
            reply = await native.serve(request.method, provider, native.raw_rest(raw, provider) or rest,
                                       request.url.query, request.headers, body,
                                       harness=_agent(request, "openai-native"))
            kind = reply.headers.pop("content-type", None)
            return StreamingResponse(reply.body, status_code=reply.status, headers=reply.headers, media_type=kind)
        except GatewayError as error:
            return _error("openai", error)

    @app.post("/gateway/openai/v1/videos")
    async def gateway_videos(request: Request):
        try:
            fields, files, form = await _form(request)
            agent = _agent(request, "openai-videos")
            with _side(request, agent, fields.get("model"), "video"):
                return JSONResponse(await videos.create(fields, files, harness=agent, form=form))
        except GatewayError as error:
            return _error("openai", error)

    @app.get("/gateway/openai/v1/videos/{video_id}")
    async def gateway_video(video_id: str):
        try:
            return JSONResponse(await videos.get(video_id))
        except GatewayError as error:
            return _error("openai", error)

    @app.get("/gateway/openai/v1/videos/{video_id}/content")
    async def gateway_video_content(video_id: str, variant: str = ""):
        try:
            data, kind = await videos.content(video_id, variant)
            return Response(data, media_type=kind)
        except GatewayError as error:
            return _error("openai", error)

    @app.post("/gateway/openai/v1/audio/speech")
    async def gateway_speech(request: Request):
        try:
            agent = _agent(request, "openai-speech")
            body = await _body(request)
            with _side(request, agent, body.get("model") if isinstance(body, dict) else "", "speech"):
                data, kind = await audio.speak(body, harness=agent)
            return Response(data, media_type=kind)
        except GatewayError as error:
            return _error("openai", error)

    async def transcribe(request: Request, operation: str):
        try:
            if not (request.headers.get("content-type") or "").startswith("multipart/form-data"):
                raise GatewayError(400, "invalid_request",
                                   "send the audio as multipart/form-data, as OpenAI's /v1/audio/transcriptions "
                                   "takes it: a file and a model")
            fields, files, _ = await _form(request)
            file = next((f for name, f in files if name == "file"), None)
            agent = _agent(request, "openai-" + operation)
            with _side(request, agent, fields.get("model"), operation):
                data, kind = await audio.transcribe({k: str(v) for k, v in fields.items()}, file, operation,
                                                    harness=agent)
            return Response(data, media_type=kind)
        except GatewayError as error:
            return _error("openai", error)

    @app.post("/gateway/openai/v1/audio/transcriptions")
    async def gateway_transcriptions(request: Request):
        return await transcribe(request, "transcription")

    @app.post("/gateway/openai/v1/audio/translations")
    async def gateway_translations(request: Request):
        return await transcribe(request, "translation")

    @app.get("/gateway/openai/v1/models/{model_id:path}")
    def gateway_openai_model(model_id: str):
        found = model_information.find_model(model_id)
        if found is None:
            return _error("openai", GatewayError(404, "not_found", f"model {model_id!r} is not set up in OpenProgram"))
        return JSONResponse(found)

    @app.get("/gateway/muse-code/models")
    def gateway_muse_models(request: Request):
        # Muse Code asks for it at its endpoint host's root, /muse-code/models,
        # served here as its own path (owner_auth, attribution.root_path)
        return JSONResponse(model_information.muse_models(_agent(request, "openai-responses")))

    # Gemini

    @app.get("/gateway/gemini/v1beta/models")
    def gateway_gemini_models(request: Request):
        return JSONResponse(gemini.models_body(_agent(request, "gemini")))

    @app.post("/gateway/gemini/v1beta/models/{call:path}")
    async def gateway_gemini(call: str, request: Request):
        return await _watched(request, "gemini", lambda: serve_gemini(call, request))

    async def serve_gemini(call: str, request: Request):
        try:
            name, method = gemini.split_call(call)
            body = await _body(request)
            if method == "countTokens":
                return JSONResponse(gemini.count_tokens(body))
            stream = method == "streamGenerateContent"
            agent = _agent(request, "gemini")
            if agent == "agy":
                # agy's subagents name only its own Gemini models: on the model
                # set for them, when the request's key may use it
                name = agy_subagent.move(name, request.headers)
            model, context, options, _ = gemini.parse_request(body, name, stream)
            upstream = await _open(request, "gemini", model, context, options,
                                   level_asked=(agent == "agy" and gemini.level_asked(body))
                                   or level_in(name))
            if stream:
                return StreamingResponse(gemini.stream_events(upstream), media_type="text/event-stream",
                                         headers=_SSE_HEADERS)
            return JSONResponse(gemini.response_body(model, await upstream.final()))
        except GatewayError as error:
            return _error("gemini", error)

    # Ollama

    @app.get("/gateway/ollama/api/version")
    def gateway_ollama_version():
        return JSONResponse(ollama.version())

    @app.get("/gateway/ollama/api/tags")
    def gateway_ollama_tags(request: Request):
        return JSONResponse(ollama.tags(_agent(request, "ollama")))

    @app.post("/gateway/ollama/api/show")
    async def gateway_ollama_show(request: Request):
        try:
            return JSONResponse(ollama.show(await _body(request)))
        except GatewayError as error:
            return _error("ollama", error)

    async def ollama_chat(request: Request, generate: bool):
        try:
            name, parsed, stream, loaded = ollama.parse_request(await _body(request), generate=generate)
            if loaded is not None:
                if stream:
                    return JSONResponse(loaded, media_type="application/x-ndjson")
                return JSONResponse(loaded)
            model, context, options = parsed
            agent = _agent(request, "ollama")
            context, vault = await masked(context, agent)
            call = await gateway_trace.open_traced(request.headers, agent, model, options, lambda: UpstreamCall.open(
                model, context, options, harness=agent, vault=vault))
            if stream:
                return StreamingResponse(ollama.stream_lines(call, name, generate),
                                         media_type="application/x-ndjson")
            return JSONResponse(ollama.reply_body(name, generate, await call.final()))
        except GatewayError as error:
            return _error("ollama", error)

    @app.post("/gateway/ollama/api/chat")
    async def gateway_ollama_chat(request: Request):
        return await ollama_chat(request, False)

    @app.post("/gateway/ollama/api/generate")
    async def gateway_ollama_generate(request: Request):
        return await ollama_chat(request, True)

    @app.post("/gateway/ollama/v1/chat/completions")
    async def gateway_ollama_chat_completions(request: Request):
        try:
            return await chat(request, "ollama")
        except GatewayError as error:
            return _error("openai", error)

    @app.get("/gateway/ollama/v1/models")
    def gateway_ollama_openai_models(request: Request):
        return JSONResponse(model_information.models_list(_agent(request, "ollama")))

    # OpenProgram's own MCP servers (mcp_serve.py, gateway_mcp.py): before
    # the signed-in servers', whose names are one path segment

    from openprogram.interfaces.server.routes import gateway_mcp
    gateway_mcp.register(app)

    @app.get("/gateway/openai/v1/openprogram/mcp")
    def gateway_own_mcp(request: Request):
        """OpenProgram's own MCP servers and the signed-in ones it lends (own_servers.py)."""
        from openprogram.models.gateway.mcp import serve as mcp_serve
        from openprogram.models.gateway import own_servers
        return JSONResponse(own_servers.listing(mcp_serve.local(request)))

    # An artifact's page, its files and its runtime's calls (artifact_page.py)

    @app.websocket("/gateway/artifacts/{ref}/_api/live")
    async def gateway_artifact_room(websocket: WebSocket, ref: str):
        from openprogram.models.gateway.artifacts import page as artifact_page
        await artifact_page.live(websocket, ref)

    @app.api_route("/gateway/artifacts/{rest:path}", methods=["GET", "HEAD", "POST"])
    async def gateway_artifact(request: Request, rest: str):
        from openprogram.models.gateway.artifacts import page as artifact_page
        return await artifact_page.serve(request, rest)

    # An MCP server OpenProgram is signed in to, with its token (mcp_forward.py)

    @app.api_route("/gateway/mcp/{name:path}", methods=["GET", "POST", "DELETE"])
    async def gateway_mcp_forward(request: Request, name: str):
        from openprogram.models.gateway.mcp import forward as mcp_forward
        return await mcp_forward.forward(request, name)

    # Anything else under /gateway/: registered last, so it is only what no
    # route above serves

    @app.api_route("/gateway/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def gateway_unknown(rest: str):
        protocol = ("anthropic" if rest.startswith("anthropic/") else "gemini" if rest.startswith("gemini/")
                    else "ollama" if rest.startswith("ollama/api/") else "openai")
        return _error(protocol, GatewayError(404, "not_found", "OpenProgram's gateway serves "
                                             + ", ".join(model_information.SERVED_APIS) + f", not /{rest}"))
