"""OpenProgram's own MCP servers on the gateway, and what they need from above the models.

  GET|POST|DELETE /gateway/mcp/openprogram/{server}[/…]   the server named (models/gateway/mcp/serve.py)
  GET|PUT /api/harnesses/{agent}/mcp-servers              which of them the agent is given (agents/own_mcp.py)

The servers live in ``openprogram/models/gateway`` (``mcp_web_search``,
``mcp_vision``, ``mcp_image``, ``mcp_browser``, ``mcp_tools`` and the
others ``mcp_serve`` finds by name). What they run that sits above the
models layer is handed down here through ``models.gateway.own_mcp_port``:
OpenProgram's web search and web fetch tools, its ``computer_use`` on a
browser and the user's browsers found, and the Runtime tools its MCP
server exposes, under that server's gates (``interfaces/mcp_server``).
Each import happens when the behaviour is called.
"""
from __future__ import annotations

import base64
from contextvars import ContextVar
from typing import Any

from fastapi import Request

_GATEWAY_LOCAL_LOOPBACK: ContextVar[bool] = ContextVar("gateway_mcp_local_loopback", default=False)


def _web_search(query: str, count: int) -> tuple[str, list[dict[str, Any]]]:
    from openprogram.programs.tools.web.web_search.web_search import search
    text, results = search(query, num_results=count)
    return text, [{"title": hit.title, "url": hit.url, "page_age": (hit.extras or {}).get("published") or None}
                  for hit in results]


def _web_fetch(url: str) -> tuple[str, str]:
    from openprogram.programs.tools.web import web_fetch
    try:
        said = web_fetch.execute(url=url, max_chars=10_000_000)
    except Exception as exc:  # noqa: BLE001 - a refused address says why
        raise ValueError(str(exc) or type(exc).__name__) from None
    if said.startswith("Error:"):
        raise ValueError(said[len("Error:"):].strip())
    head, _, rest = said.partition("\n")
    final = head[2:].strip() if head.startswith("# ") else url
    if rest.startswith("(content-type:"):
        rest = rest.partition("\n")[2]
    return final, rest.lstrip("\n")


def _browsers() -> list[dict[str, Any]]:
    from openprogram.programs.applications.browser import extension
    return extension.status()


def _image(value: Any) -> tuple[str, str]:
    if isinstance(value, bytes):
        from openprogram.models.gateway.mcp.vision import sniff
        return sniff(value) or "image/png", base64.b64encode(value).decode("ascii")
    text = str(value)
    if text.startswith("data:"):
        head, _, data = text.partition(",")
        return head[5:].split(";", 1)[0] or "image/png", data
    return "image/png", text


def _browser(call: dict[str, Any], session: str) -> dict[str, Any]:
    from openprogram.programs.tools.computer_use.computer_use.tool import run
    result = run(call, session)
    return {"text": result.text or "", "images": [_image(image) for image in result.images or []],
            "is_error": bool(result.is_error)}


def _service(client: str):
    from openprogram.interfaces.mcp_server.service import MCPService
    from openprogram.runtime.permissions.authority import mcp_client_authority
    from openprogram.interfaces.mcp_server.service import MCPClientContext
    return MCPService(MCPClientContext(client_id=client, authority=mcp_client_authority(client)))


def _runtime_tools(client: str) -> list[dict[str, Any]]:
    from openprogram.interfaces.mcp_server.contracts import get_live_control_mcp_tools

    service = _service(client)
    try:
        tools = [
            {"name": tool.name, "description": tool.description, "inputSchema": tool.parameters}
            for tool in service.exposed_runtime_tools()
        ]
        if _GATEWAY_LOCAL_LOOPBACK.get() and service.live_control_enabled():
            for live_tool in get_live_control_mcp_tools():
                tools.append(
                    {
                        "name": live_tool.name,
                        "description": live_tool.description or "",
                        "inputSchema": live_tool.inputSchema,
                    }
                )
        return tools
    finally:
        service.close_idle()


async def _call_runtime_tool(client: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    import asyncio
    import uuid

    from mcp.shared.exceptions import McpError
    import mcp.types as mcp_types

    from openprogram.interfaces.mcp_server.contracts import (
        LIVE_CONTROL_TOOL_NAMES,
        build_structured_content,
        validate_tool_call,
    )
    from openprogram.interfaces.mcp_server.tools import to_mcp_content

    service = _service(client)
    try:
        if name in LIVE_CONTROL_TOOL_NAMES:
            if not (_GATEWAY_LOCAL_LOOPBACK.get() and service.live_control_enabled()):
                raise LookupError(name)
            try:
                validated = validate_tool_call(name, arguments, include_live_control=True)
            except McpError as error:
                if error.error.code == mcp_types.INVALID_PARAMS:
                    raise ValueError(error.error.message) from None
                raise LookupError(name) from None
            if name == "live_status":
                result = await asyncio.to_thread(service.live_status)
            elif name == "live_annotate":
                result = await asyncio.to_thread(
                    service.live_annotate,
                    validated["x"],
                    validated["y"],
                    width=validated.get("width", 0.0),
                    height=validated.get("height", 0.0),
                    label=validated.get("label", ""),
                    kind=validated.get("kind", "pin"),
                )
            else:
                result = await service.live_request(validated["task"])
            content = [block.model_dump(exclude_none=True) for block in to_mcp_content(result)]
            out: dict[str, Any] = {"content": content, "isError": bool(result.is_error)}
            structured = build_structured_content(name, result)
            if structured is not None:
                out["structuredContent"] = structured
            return out

        if name not in {tool.name for tool in service.exposed_runtime_tools()}:
            raise LookupError(name)
        try:
            result = await service.tool_call(name, arguments, call_id=uuid.uuid4().hex,
                                             cancel_event=asyncio.Event(), on_progress=None)
        except McpError as error:
            if error.error.code == mcp_types.INVALID_PARAMS:
                raise ValueError(error.error.message) from None
            raise LookupError(name) from None
        content = [block.model_dump(exclude_none=True) for block in to_mcp_content(result)]
        return {"content": content, "isError": bool(result.is_error)}
    finally:
        await service.aclose()


def _sessions_list(
    *,
    agent: str = "",
    status: str = "",
    query: str = "",
    limit: int = 20,
    include_preview: bool = False,
    sync: bool = False,
) -> str:
    from openprogram.programs.tools.agents.send_message.list_agents.list_agents import (
        _list_agents_impl,
    )
    return _list_agents_impl(
        scope="all",
        limit=max(1, min(int(limit or 20), 100)),
        harness=agent or "",
        status=status or "",
        query=query or "",
        include_preview=bool(include_preview),
        sync=bool(sync),
    )


def _normalize_session_ref(ident: str) -> str:
    """Strip ``<agent>:`` prefix when ``search_sessions`` formatted a ref."""
    text = (ident or "").strip()
    if ":" in text:
        from openprogram.runtime.context.session_database import default_db
        prefix, _, rest = text.partition(":")
        if rest and not default_db().get_session(prefix):
            return rest.strip()
    return text


def _resolve_bridge_session(session_ref: str) -> tuple[dict | None, str | None]:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.addressing import (
        AddressRefused,
        addressable_conversation,
        resolve_conversation,
    )

    ident = _normalize_session_ref(session_ref)
    if not ident:
        return None, "session is required (pass a session id or title)."
    try:
        row = resolve_conversation("", ident)
    except AddressRefused as exc:
        return None, str(exc)
    if not addressable_conversation(row):
        return None, f"session {ident!r} cannot accept messages."
    return default_db().get_session(str(row["id"])) or row, None


def _session_send(
    *,
    session: str,
    message: str,
    sender_label: str = "external-agent",
    wait: bool = True,
    timeout_seconds: int = 300,
    steer: bool = False,
) -> str:
    from openprogram.runtime.conversation.peer_agents import inbox, steer as steer_mod
    from openprogram.runtime.conversation.peer_agents.delivery import (
        external_harness_header,
        target_uses_harness,
    )
    from openprogram.runtime.jobs import agent_result, get_runner
    from openprogram.runtime.jobs.types import Job, JobStatus, is_terminal, mint_job_id
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.authority import normalize_authority

    row, err = _resolve_bridge_session(session)
    if err or row is None:
        raise ValueError(err or "session not found")
    sid = str(row["id"])
    text = (message or "").strip()
    if not text:
        raise ValueError("message is empty")

    tip = row.get("head_id") or None
    agent_id = str(row.get("agent_id") or "main")
    authority = local_owner_authority()
    header = (
        external_harness_header(f"mcp:{sender_label}", sender_label)
        if target_uses_harness(sid, tip)
        else f"[message from external agent {sender_label}]\n\n"
    )
    prompt = header + text
    runner = get_runner()

    if inbox.target_busy(sid, tip, ""):
        if steer:
            exec_id = steer_mod.active_steerable_execution(sid, tip)
            if exec_id is not None:
                command_id = steer_mod.submit(
                    exec_id, prompt, sender_session_id=f"mcp:{sender_label}",
                    sender_name=sender_label, authority=authority,
                )
                if command_id is not None:
                    return f"[steering] execution_id={exec_id} session={sid}\nInjected into running turn."
        job_id = mint_job_id()
        intent = {
            "message": text,
            "sender_session_id": f"mcp:{sender_label}",
            "sender_msg_id": "",
            "sender_agent_id": sender_label,
            "agent_id": agent_id,
            "chain_messages": 0,
            "chain_generations": 0,
            "target_head_id": tip or "",
            "job_id": job_id,
            "tracked_job": False,
            "authority": authority,
            "scope": "session",
            "sender_name": sender_label,
            "label": row.get("title") or sid,
            "advance_head": True,
            "source": "mcp_bridge",
        }
        job = Job(
            id=job_id,
            parent_session_id=sid,
            prompt=prompt,
            agent_id=agent_id,
            subject=text[:60],
            description=prompt,
            context_mode="inherit" if tip else "clean",
            parent_msg_id=tip,
            label=str(row.get("title") or "") or None,
            wait=bool(wait),
            source="mcp_bridge",
            creates_agent=False,
            advance_head=True,
            relation="linked",
            message_origin="agent_delivery",
            deferred_inbox=intent,
            status=JobStatus.PENDING,
            **normalize_authority(authority),
        )
        runner.admit_job_entity(job, creates_agent=False, dispatch_ready=False)
        try:
            queued = inbox.enqueue(sid, **intent)
        except Exception:
            runner.cancel_execution(job.id, reason="mcp enqueue failed")
            raise
        if queued == "duplicate":
            runner.cancel_execution(job.id, reason="duplicate mcp message")
            return f"[queued] duplicate message already pending for session={sid}."
        inbox.drain(sid)
    else:
        job_id = runner.spawn_job(
            session_id=sid,
            prompt=prompt,
            agent_id=agent_id,
            subject=text[:60],
            description=prompt,
            context_mode="inherit" if tip else "clean",
            parent_msg_id=tip,
            label=str(row.get("title") or "") or None,
            wait=bool(wait),
            creates_agent=False,
            advance_head=True,
            source="mcp_bridge",
            message_origin="agent_delivery",
            authority=authority,
        )

    if not wait:
        return f"[delivered] execution_id={job_id} session={sid}\nTurn started in background."
    timeout = max(5.0, min(float(timeout_seconds or 300), 1800.0))
    finished = runner.await_job(job_id, timeout=timeout)
    if finished is None or not is_terminal(finished.status):
        return (
            f"[running] execution_id={job_id} session={sid}\n"
            f"Still running after {int(timeout)}s; check progress with read_session(session={sid!r})."
        )
    rendered = agent_result.render(finished)
    return f"[reply] session={sid} execution_id={finished.id}\n{rendered}"


def _session_create(
    *,
    title: str = "",
    harness: str = "",
    model: str = "",
    working_dir: str = "",
    agent_id: str = "",
    prompt: str = "",
    sender_label: str = "external-agent",
    wait: bool = True,
    timeout_seconds: int = 300,
) -> str:
    from openprogram.programs.tools.agents.send_message.manage_session.manage_session import (
        _manage_session_impl,
    )

    out = _manage_session_impl(
        action="create",
        title=title,
        harness=harness,
        model=model,
        working_dir=working_dir,
        agent_id=agent_id,
    )
    if out.startswith("[manage_session error]"):
        raise ValueError(out)
    import re
    match = re.search(r"session_id=([^\s]+)", out)
    if not match or not (prompt or "").strip():
        return out
    sid = match.group(1)
    reply = _session_send(
        session=sid,
        message=prompt,
        sender_label=sender_label,
        wait=wait,
        timeout_seconds=timeout_seconds,
    )
    return f"{out}\n\n{reply}"


def _session_manage(
    *,
    action: str,
    session: str = "",
    title: str = "",
    harness: str = "",
    model: str = "",
    working_dir: str = "",
    permission_mode: str = "",
    archived: bool | None = None,
    refresh: bool = False,
) -> str:
    from openprogram.programs.tools.agents.send_message.manage_session.manage_session import (
        _manage_session_impl,
    )

    sid = _normalize_session_ref(session)
    out = _manage_session_impl(
        action=action,
        session_id=sid,
        title=title,
        harness=harness,
        model=model,
        working_dir=working_dir,
        permission_mode=permission_mode,
        archived=archived,
        refresh=refresh,
    )
    if out.startswith("[manage_session error]"):
        raise ValueError(out)
    return out


def _session_stop(
    *,
    session: str,
    archive: bool = False,
    reason: str = "",
) -> str:
    from openprogram.programs.tools.agents.send_message.close_agent.close_agent import (
        _close_agent_impl,
    )

    ident = _normalize_session_ref(session)
    out = _close_agent_impl(target=ident, reason=reason, stop_only=not bool(archive))
    if out.startswith("[close_agent error]") or out.startswith("[close_agent refused]"):
        raise ValueError(out)
    return out


def _conversation_tool(name: str) -> Any:
    """A tool outside agents are given for their conversation; None when it is turned off."""
    from openprogram.programs._host.runtime import current_tool, get
    from openprogram.programs.tools.disabled import read_disabled_tools
    found = None if name in read_disabled_tools() else get(name)
    return current_tool(found) if found is not None else None


def _conversation_tools(turn: str) -> list[dict[str, Any]]:
    from openprogram.runtime.harnesses import host_tools
    return host_tools.listed(turn)


def _call_conversation_tool(turn: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from openprogram.runtime.harnesses import host_tools
    return host_tools.call(turn, name, arguments)


def register_ports() -> None:
    """Hands the servers what they run from above the models layer."""
    from openprogram.models.gateway import own_mcp_port
    from openprogram.runtime.harnesses import host_tools
    host_tools.register(_conversation_tool)
    own_mcp_port.register(
        web_search=_web_search,
        web_fetch=_web_fetch,
        browsers=_browsers,
        browser=_browser,
        runtime_tools=_runtime_tools,
        call_runtime_tool=_call_runtime_tool,
        sessions_list=_sessions_list,
        session_send=_session_send,
        session_create=_session_create,
        session_manage=_session_manage,
        session_stop=_session_stop,
        conversation_tools=_conversation_tools,
        call_conversation_tool=_call_conversation_tool,
    )


def _rewire(agent_id: str) -> bool:
    """A connected agent written again, so the servers it is given now go in."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.lifecycle import automatic_options
    record = stash.entry(agent_id)
    if record is None:
        return False
    engine.connect(agent_id, dict(record.get("values") or {}), options=automatic_options(agent_id))
    return True


def register(app) -> None:
    register_ports()

    @app.get("/api/harnesses/builtin-mcp")
    def builtin_mcp():
        from openprogram.models.gateway.agents import all_agents, own_mcp
        agents = [a for a in all_agents() if a.id in {"claude_code", "codex", "codex_cli", "claude_desktop"}
                  or a.id.startswith(("claude_code#", "claude_code@wsl:"))]
        return {"agents": [{"id": a.id, "label": a.name, "servers": own_mcp.rows(a.id)} for a in agents]}

    @app.get("/api/harnesses/{agent_id}/mcp-servers")
    def harness_mcp_servers(agent_id: str):
        """The gateway's own MCP servers, and which ``agent_id`` is given (own_mcp.py)."""
        from openprogram.models.gateway.agents import own_mcp
        return {"agent": agent_id, "servers": own_mcp.rows(agent_id)}

    @app.patch("/api/harnesses/{agent_id}/mcp-servers")
    @app.put("/api/harnesses/{agent_id}/mcp-servers")
    async def harness_mcp_servers_put(agent_id: str, request: Request):
        """Picks the gateway's own MCP servers ``agent_id`` is given
        (``{"servers": [name, …]}``, or ``null`` for the default) and writes
        a connected agent again."""
        import asyncio

        from fastapi.responses import JSONResponse

        from openprogram.models.gateway.agents import find, own_mcp
        if find(agent_id) is None:
            return JSONResponse({"error": f"no agent {agent_id}"}, status_code=404)
        try:
            body = await request.json()
        except ValueError:
            body = None
        names = body.get("servers") if isinstance(body, dict) else None
        if request.method == "PATCH":
            server = body.get("server") if isinstance(body, dict) else None
            if not own_mcp.offer(server) or not isinstance(body.get("given"), bool):
                return JSONResponse({"error": "send a server name and a boolean given"}, status_code=400)
            own_mcp.set_given(agent_id, server, body["given"])
        elif names is None:
            own_mcp.unpick(agent_id)
        elif isinstance(names, list) and all(isinstance(n, str) for n in names):
            own_mcp.pick(agent_id, names)
        else:
            return JSONResponse({"error": "servers is a list of server names, or null"}, status_code=400)
        try:
            rewired = await asyncio.to_thread(_rewire, agent_id)
        except Exception as exc:  # noqa: BLE001 - the picks stand; the agent is written on its next connect
            return JSONResponse({"agent": agent_id, "servers": own_mcp.rows(agent_id), "rewired": False,
                                 "error": str(exc)})
        return {"agent": agent_id, "servers": own_mcp.rows(agent_id), "rewired": rewired}

    @app.api_route("/gateway/mcp/openprogram/{rest:path}", methods=["GET", "POST", "DELETE"])
    async def gateway_mcp_own(request: Request, rest: str):
        from openprogram.interfaces.server.owner_auth import is_local_loopback_request
        from openprogram.models.gateway.mcp import serve as mcp_serve

        token = _GATEWAY_LOCAL_LOOPBACK.set(
            is_local_loopback_request(request, require_same_origin_site=False)
        )
        try:
            return await mcp_serve.dispatch(request, rest)
        finally:
            _GATEWAY_LOCAL_LOOPBACK.reset(token)


__all__ = ["register", "register_ports"]
