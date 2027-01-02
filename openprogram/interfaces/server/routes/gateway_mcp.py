"""OpenProgram's own MCP servers on the gateway, and what they need from above the models.

  GET|POST|DELETE /gateway/mcp/openprogram/{server}[/…]   the server named (models/gateway/mcp/serve.py)
  GET|PUT /api/harnesses/{agent}/mcp-servers              which of them the agent is given (agents/own_mcp.py)
  GET /api/harnesses/bus-mcp                              standalone openprogram-sessions MCP status (agents/bus_wiring.py)
  PUT /api/harnesses/{agent}/bus-mcp                      enable/disable standalone openprogram-sessions MCP

The servers live in ``openprogram/models/gateway`` (``mcp_web_search``,
``mcp_vision``, ``mcp_image``, ``mcp_browser``, ``mcp_tools`` and the
others ``mcp_serve`` finds by name). What they run that sits above the
models layer is handed down here through ``models.gateway.own_mcp_port``.
Each import happens when the behaviour is called.
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import re
from contextvars import ContextVar
from typing import Any

from fastapi import Request

_GATEWAY_LOCAL_LOOPBACK: ContextVar[bool] = ContextVar("gateway_mcp_local_loopback", default=False)

_BUS_ERROR_PREFIXES = (
    "[bus_",
    "[send_message error]",
    "[send_message refused]",
    "[manage_session error]",
    "[close_agent error]",
    "[close_agent refused]",
    "[read_conversation error]",
)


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
    from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
    from openprogram.runtime.permissions.authority import mcp_client_authority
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

    import mcp.types as mcp_types
    from mcp.shared.exceptions import McpError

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


# -- Unified Agent Bus integration ------------------------------------------

def _load_peer_submodule(subname: str) -> Any | None:
    """Import ``openprogram.runtime.conversation.peer_agents.<subname>`` when available."""
    import importlib
    import sys

    full_name = f"openprogram.runtime.conversation.peer_agents.{subname}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    try:
        return importlib.import_module(full_name)
    except ImportError:
        return None


def _load_bus() -> Any | None:
    return _load_peer_submodule("bus")


def _normalize_session_ref(ident: str) -> str:
    """Strip ``<agent>:`` prefix when ``search_sessions`` formatted a ref, preserving ``SID:HEAD`` and ``@role``."""
    text = (ident or "").strip()
    if not text or text.startswith("@"):
        return text
    if ":" in text:
        prefix, _, rest = text.partition(":")
        if rest and not rest.startswith("@"):
            from openprogram.runtime.context.session_database import default_db
            known_agents = {
                "openprogram", "codex", "claude-code", "claude_code",
                "antigravity", "cursor", "gemini-cli", "gemini_cli",
                "deepseek-harness", "deepseek_harness", "hermes",
            }
            if prefix.lower() in known_agents and not default_db().get_session(prefix):
                return rest.strip()
    return text


def _resolve_bus_caller(
    bus_mod: Any,
    *,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> Any:
    return bus_mod.resolve_caller(
        bus_token=str(bus_token or "").strip(),
        from_session=_normalize_session_ref(from_session),
        external_agent=str(external_agent or "").strip(),
        external_thread_id=str(external_thread_id or "").strip(),
        cwd=str(cwd or "").strip(),
        local=bool(local),
    )


def _format_bus_output(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if value.get("error"):
            raise ValueError(str(value["error"]))
        if "text" in value and isinstance(value["text"], str) and len(value) == 1:
            return value["text"]
        if "output" in value and isinstance(value["output"], str) and len(value) == 1:
            return value["output"]
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _check_bus_error(text: str) -> str:
    lowered = text.lstrip()
    if any(lowered.startswith(prefix) and ("error]" in lowered[:40] or "refused]" in lowered[:40])
           for prefix in _BUS_ERROR_PREFIXES):
        raise ValueError(text)
    return text


def _invoke_bus(fn: Any, caller: Any, **candidates: Any) -> str:
    """Invoke a canonical ``peer_agents.bus`` operation, matching its parameter names cleanly."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return _format_bus_output(fn(caller, **candidates))

    params = list(sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)

    pos_args: list[Any] = []
    kw_args: dict[str, Any] = {}
    if has_var_pos and has_var_kw:
        # Mock or generic wrapper: pass caller positionally and canonical kwargs.
        canonical_skip = {"alias_map"}
        kw_args = {k: v for k, v in candidates.items() if k not in canonical_skip}
        return _format_bus_output(fn(caller, **kw_args))

    remaining_params = list(params)
    caller_bound = False
    if remaining_params:
        first = remaining_params[0]
        if first.name in ("caller", "ctx", "context", "caller_ctx"):
            if first.kind == inspect.Parameter.KEYWORD_ONLY:
                kw_args[first.name] = caller
            else:
                pos_args.append(caller)
            remaining_params = remaining_params[1:]
            caller_bound = True

    accepted = {p.name for p in remaining_params if p.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )}
    if not caller_bound:
        for cand_name in ("caller", "caller_ctx"):
            if cand_name in accepted:
                kw_args[cand_name] = caller
                break
    alias_groups: tuple[tuple[str, ...], ...] = (
        ("to", "target", "session", "session_id"),
        ("harness", "agent"),
        ("wait_for_reply", "wait"),
        ("working_dir", "cwd"),
        ("include_function_calls", "include_tools"),
        ("name", "title"),
        ("brief", "prompt"),
        ("text", "message"),
        ("owner_role", "assignee"),
        ("result", "note"),
    )
    for key, val in candidates.items():
        if has_var_kw or key in accepted:
            kw_args[key] = val
            continue
        for group in alias_groups:
            if key in group:
                for alt in group:
                    if alt in accepted and alt not in kw_args:
                        kw_args[alt] = val
                        break
    return _format_bus_output(fn(*pos_args, **kw_args))


def _peer_client_slug(agent_name: str) -> str:
    return hashlib.sha256((agent_name or "external").strip().encode("utf-8")).hexdigest()[:16]


def _fallback_caller_identity(
    *,
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
) -> tuple[str, str, dict[str, Any], str | None]:
    """Safe non-escalating caller identity & authority when ``peer_agents.bus`` is unavailable.

    Unbound external MCP calls receive ``paired`` non-interactive client
    authority, and bound session calls inherit that session's persisted
    authority narrowed to non-interactive mode.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.addressing import (
        AddressRefused,
        resolve_conversation,
    )
    from openprogram.runtime.permissions.authority import (
        authority_from_message,
        mcp_client_authority,
    )
    from openprogram.runtime.permissions.modes import normalize_permission

    db = default_db()
    caller_sid = ""
    caller_turn = ""
    try:
        from openprogram.runtime.execution.run_control.binding import _current_session_id
        from openprogram.state.store import _current_turn_id
        caller_sid = str(_current_session_id.get(None) or "")
        caller_turn = str(_current_turn_id.get() or "")
    except Exception:
        caller_sid = ""

    if not caller_sid and (from_session or "").strip():
        ref = _normalize_session_ref(from_session)
        row = db.get_session(ref)
        if row is None:
            try:
                row = resolve_conversation("", ref)
            except AddressRefused:
                row = None
        if isinstance(row, dict) and row.get("id"):
            caller_sid = str(row["id"])

    norm_agent = (external_agent or "").strip().lower().replace("_", "-")
    if not caller_sid and (external_thread_id or cwd):
        norm_cwd = str(cwd or "").strip().rstrip("/")
        for row in db.list_sessions(limit=200) or ():
            if row.get("archived"):
                continue
            imp = row.get("imported_from") if isinstance(row.get("imported_from"), dict) else {}
            row_agent = str(row.get("harness") or imp.get("agent") or "").lower().replace("_", "-")
            if norm_agent and norm_agent not in ("mcp", "external-agent") and row_agent and row_agent != norm_agent:
                continue
            if external_thread_id and str(imp.get("source_id") or "") == external_thread_id:
                caller_sid = str(row.get("id") or "")
                break
            row_cwd = str(row.get("work_dir") or imp.get("cwd") or "").rstrip("/")
            if norm_cwd and row_cwd and row_cwd == norm_cwd and not external_thread_id:
                caller_sid = str(row.get("id") or "")
                break

    caller_mode: str | None = None
    authority: dict[str, Any] = {}
    if caller_sid:
        row = db.get_session(caller_sid) or {}
        anchor = caller_turn or str(row.get("head_id") or "")
        caller_mode = normalize_permission(row.get("permission_mode"))
        if anchor:
            authority = dict(authority_from_message(caller_sid, anchor) or {})
        if authority:
            authority["interaction"] = "non-interactive"

    if not authority:
        authority = mcp_client_authority(_peer_client_slug(external_agent or "external"))
    return caller_sid, caller_turn, authority, caller_mode


def _resolve_bridge_session(session_ref: str, caller_sid: str = "") -> tuple[dict | None, str | None]:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.addressing import (
        AddressRefused,
        addressable_conversation,
        resolve_conversation,
    )

    ident = _normalize_session_ref(session_ref)
    if not ident:
        return None, "session is required (pass a session id or title)."
    sid_part, sep, _head_part = ident.partition(":")
    lookup = sid_part if (sep and default_db().get_session(sid_part) is not None) else ident
    try:
        row = resolve_conversation(caller_sid, lookup)
    except AddressRefused as exc:
        return None, str(exc)
    if not addressable_conversation(row):
        return None, f"session {ident!r} cannot accept messages."
    return default_db().get_session(str(row["id"])) or row, None


def _sessions_list(
    *,
    agent: str = "",
    status: str = "",
    query: str = "",
    limit: int = 20,
    include_preview: bool = False,
    sync: bool = False,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    capped = max(1, min(int(limit or 20), 100))
    bus_mod = _load_bus()
    if bus_mod is not None and hasattr(bus_mod, "bus_list"):
        caller = _resolve_bus_caller(
            bus_mod, bus_token=bus_token, from_session=from_session,
            external_agent=external_agent, external_thread_id=external_thread_id,
            cwd=cwd, local=local,
        )
        return _check_bus_error(_invoke_bus(
            bus_mod.bus_list,
            caller,
            scope="all",
            harness=agent or "",
            status=status or "",
            query=query or "",
            limit=capped,
            include_preview=bool(include_preview),
            sync=bool(sync),
        ))
    from openprogram.programs.tools.agents.send_message.list_agents.list_agents import (
        _list_agents_impl,
    )
    return _list_agents_impl(
        scope="all",
        limit=capped,
        harness=agent or "",
        status=status or "",
        query=query or "",
        include_preview=bool(include_preview),
        sync=bool(sync),
    )


def _session_read(
    *,
    session: str = "",
    head_id: str = "",
    start_turn: int = 0,
    end_turn: int = 0,
    no_tools: bool = False,
    find: str = "",
    max_chars: int = 20_000,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    raw_ref = (session or "").strip()
    if not raw_ref:
        raise ValueError("session is required")
    # Preserve magpie's ``<agent>:<sid>`` mismatch rejection when an explicit agent prefix is given.
    if ":" in raw_ref and not raw_ref.startswith("@"):
        prefix, _, rest = raw_ref.partition(":")
        if prefix and rest:
            from openprogram.models.gateway.mcp.sessions import agent_of as mcp_agent_of
            from openprogram.runtime.context.session_database import default_db
            db = default_db()
            if db.get_session(prefix) is None:
                cand_row = db.get_session(rest)
                if cand_row is not None and mcp_agent_of(cand_row) != prefix.lower().replace("_", "-"):
                    raise ValueError(f"no session {raw_ref}")

    norm_target = _normalize_session_ref(raw_ref)
    bus_mod = _load_bus()
    if bus_mod is not None and hasattr(bus_mod, "bus_read"):
        caller = _resolve_bus_caller(
            bus_mod, bus_token=bus_token, from_session=from_session,
            external_agent=external_agent, external_thread_id=external_thread_id,
            cwd=cwd, local=local,
        )
        return _check_bus_error(_invoke_bus(
            bus_mod.bus_read,
            caller,
            target=norm_target,
            head_id=head_id or "",
            start_turn=int(start_turn or 0),
            end_turn=int(end_turn or 0),
            include_function_calls=not bool(no_tools),
            max_chars=int(max_chars or 20_000),
            find=find or "",
        ))

    from openprogram.programs.tools.knowledge.read_conversation import _read_conversation_impl
    out = _read_conversation_impl(
        session_id=norm_target,
        head_id=head_id or "",
        start_turn=int(start_turn or 0),
        end_turn=int(end_turn or 0),
        include_function_calls=not bool(no_tools),
        max_chars=int(max_chars or 20_000),
        find=find or "",
    )
    return _check_bus_error(out)


def _session_send(
    *,
    session: str = "",
    to: str = "",
    message: str = "",
    sender_label: str = "external-agent",
    wait: bool = False,
    wait_for_reply: bool | None = None,
    notify_when_idle: bool = False,
    timeout_seconds: float = 180.0,
    steer: bool = False,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    target_raw = (to or session or "").strip()
    if not target_raw:
        raise ValueError("target `to` / `session` is required")
    eff_wait = bool(wait if wait_for_reply is None else wait_for_reply)
    eff_agent = (external_agent or sender_label or "external-agent").strip()
    norm_target = _normalize_session_ref(target_raw)

    bus_mod = _load_bus()
    if bus_mod is not None and hasattr(bus_mod, "bus_send"):
        caller = _resolve_bus_caller(
            bus_mod, bus_token=bus_token, from_session=from_session,
            external_agent=eff_agent, external_thread_id=external_thread_id,
            cwd=cwd, local=local,
        )
        return _check_bus_error(_invoke_bus(
            bus_mod.bus_send,
            caller,
            to=norm_target,
            message=message or "",
            wait_for_reply=eff_wait,
            notify_when_idle=bool(notify_when_idle),
            steer=bool(steer),
            timeout_seconds=float(timeout_seconds or 180.0),
        ))

    from openprogram.runtime.conversation.peer_agents import inbox, steer as steer_mod
    from openprogram.runtime.conversation.peer_agents.delivery import (
        external_harness_header,
        sender_header,
        target_label,
        target_uses_harness,
    )
    from openprogram.runtime.conversation.peer_agents.dispatch import hand_over
    from openprogram.runtime.jobs import agent_result, get_runner, notices
    from openprogram.runtime.jobs.chain_budgets import closes_cycle, current_chain_ancestors
    from openprogram.runtime.jobs.types import Job, JobStatus, is_terminal, mint_job_id
    from openprogram.state.authority import normalize_authority

    caller_sid, caller_turn, authority, _caller_mode = _fallback_caller_identity(
        from_session=from_session,
        external_agent=eff_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
    )
    row, err = _resolve_bridge_session(norm_target, caller_sid=caller_sid)
    if err or row is None:
        raise ValueError(err or "session not found")
    sid = str(row["id"])
    if caller_sid and sid == caller_sid:
        raise ValueError(f"cannot send a message to the caller's own session ({sid})")

    tip = row.get("head_id") or None
    if eff_wait and closes_cycle(sid, str(tip or "")):
        raise ValueError(f"refused cycle: {sid} is already waiting on this message chain")

    text = (message or "").strip()
    if notify_when_idle and not text:
        if not caller_sid:
            raise ValueError("notify_when_idle with an empty message requires a bound caller session (from_session or bus_token)")
        if not inbox.target_busy(sid, tip, caller_sid):
            reply_now = notices.tip_reply(sid, tip) or "(no text)"
            return f"[idle] {sid} is not running anything. Its latest reply:\n{reply_now}"
        notices.watch(
            sender_session_id=caller_sid,
            target_session_id=sid,
            target_head_id=str(tip or ""),
            label=target_label(sid, str(tip or ""), caller_sid),
            agent_id=str(row.get("agent_id") or "main"),
            chain_messages=0,
            chain_generations=0,
            authority=authority,
        )
        return f"[watching] {sid} is busy. One wakeup notice will be delivered when it goes idle."

    if not text:
        raise ValueError("message is empty")

    agent_id = str(row.get("agent_id") or "main")
    sender_id_label = caller_sid or f"mcp:{eff_agent}"
    if target_uses_harness(sid, tip):
        meta_line = f"[OpenProgram session_id={sid} caller_session_id={caller_sid}]\n" if caller_sid else f"[OpenProgram session_id={sid}]\n"
        header = meta_line + external_harness_header(sender_id_label, eff_agent)
    elif caller_sid:
        header = sender_header(caller_sid, caller_turn or "external", eff_agent, other_conversation=True)
    else:
        header = f"[message from external agent {eff_agent}]\n\n"
    prompt = header + text
    runner = get_runner()

    if inbox.target_busy(sid, tip, caller_sid):
        if steer:
            exec_id = steer_mod.active_steerable_execution(sid, tip)
            if exec_id is not None:
                command_id = steer_mod.submit(
                    exec_id, prompt, sender_session_id=sender_id_label,
                    sender_name=eff_agent, authority=authority,
                )
                if command_id is not None:
                    return f"[steering] execution_id={exec_id} session={sid}\nInjected into running turn."

    ancestors = list(current_chain_ancestors())
    if caller_sid and caller_sid not in ancestors:
        ancestors.append(caller_sid)

    job = Job(
        id=mint_job_id(),
        parent_session_id=sid,
        caller_session_id=caller_sid or None,
        prompt=prompt,
        agent_id=agent_id,
        subject=text[:60],
        description=prompt,
        context_mode="inherit" if tip else "clean",
        parent_msg_id=tip,
        label=str(row.get("title") or "") or None,
        wait=eff_wait,
        source="mcp_bridge",
        creates_agent=False,
        advance_head=True,
        relation="linked",
        message_origin="agent_delivery",
        chain_ancestors=tuple(ancestors),
        status=JobStatus.PENDING,
        **normalize_authority(authority),
    )
    kind = hand_over(
        job, message=text, sender_session_id=sender_id_label, sender_msg_id=caller_turn or "external",
        sender_agent_id=eff_agent, agent_id=agent_id, chain_messages=0, chain_generations=0,
        target_head_id=tip or "", authority=authority, scope="session", sender_name=eff_agent,
        label=str(row.get("title") or sid), advance_head=True,
    )
    job_id = job.id
    if kind == "duplicate":
        return f"[queued] duplicate message already pending for session={sid}."

    if notify_when_idle and caller_sid:
        notices.watch(
            sender_session_id=caller_sid,
            target_session_id=sid,
            target_head_id=str(tip or ""),
            label=target_label(sid, str(tip or ""), caller_sid),
            agent_id=agent_id,
            chain_messages=0,
            chain_generations=0,
            authority=authority,
        )

    if not eff_wait:
        note = "Turn started in background." if kind == "delivered" else "It runs when the current turn ends."
        return f"[{kind}] execution_id={job_id} session={sid}\n{note}"
    timeout = max(1.0, min(float(timeout_seconds or 180.0), 1800.0))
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
    permission_mode: str = "",
    prompt: str = "",
    sender_label: str = "external-agent",
    wait: bool = True,
    timeout_seconds: float = 180.0,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    eff_agent = (external_agent or sender_label or "external-agent").strip()
    bus_mod = _load_bus()
    if bus_mod is not None and hasattr(bus_mod, "bus_spawn"):
        caller = _resolve_bus_caller(
            bus_mod, bus_token=bus_token, from_session=from_session,
            external_agent=eff_agent, external_thread_id=external_thread_id,
            cwd=cwd, local=local,
        )
        return _check_bus_error(_invoke_bus(
            bus_mod.bus_spawn,
            caller,
            title=title,
            harness=harness,
            model=model,
            working_dir=working_dir,
            agent_id=agent_id,
            permission_mode=permission_mode,
            prompt=prompt,
            wait_for_reply=bool(wait),
            timeout_seconds=float(timeout_seconds or 180.0),
        ))

    from openprogram.programs.tools.agents.send_message.manage_session.manage_session import (
        _manage_session_impl,
    )
    from openprogram.runtime.permissions.delegation import stricter_mode

    _caller_sid, _caller_turn, authority, caller_mode = _fallback_caller_identity(
        from_session=from_session,
        external_agent=eff_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
    )
    clamped_perm = stricter_mode(caller_mode, permission_mode) if (caller_mode and permission_mode) else (permission_mode or caller_mode or "")
    if authority.get("authority_tier") != "owner" and permission_mode and permission_mode in ("auto", "bypass"):
        clamped_perm = stricter_mode("ask", permission_mode) or "ask"

    out = _manage_session_impl(
        action="create",
        title=title,
        harness=harness,
        model=model,
        working_dir=working_dir,
        agent_id=agent_id,
        permission_mode=clamped_perm or "",
    )
    if out.startswith("[manage_session error]"):
        raise ValueError(out)
    match = re.search(r"session_id=([^\s]+)", out)
    if not match or not (prompt or "").strip():
        return out
    sid = match.group(1)
    reply = _session_send(
        session=sid,
        message=prompt,
        sender_label=eff_agent,
        wait=wait,
        timeout_seconds=timeout_seconds,
        bus_token=bus_token,
        from_session=from_session,
        external_agent=eff_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
        local=local,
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
    agent_id: str = "",
    permission_mode: str = "",
    archived: bool | None = None,
    refresh: bool = False,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    sid = _normalize_session_ref(session)
    bus_mod = _load_bus()
    if bus_mod is not None and hasattr(bus_mod, "bus_control"):
        caller = _resolve_bus_caller(
            bus_mod, bus_token=bus_token, from_session=from_session,
            external_agent=external_agent, external_thread_id=external_thread_id,
            cwd=cwd, local=local,
        )
        return _check_bus_error(_invoke_bus(
            bus_mod.bus_control,
            caller,
            action=action,
            session_id=sid,
            title=title,
            harness=harness,
            model=model,
            working_dir=working_dir,
            agent_id=agent_id,
            permission_mode=permission_mode,
            archived=archived,
            refresh=bool(refresh),
        ))

    from openprogram.programs.tools.agents.send_message.manage_session.manage_session import (
        _manage_session_impl,
    )
    from openprogram.runtime.permissions.delegation import stricter_mode

    _caller_sid, _caller_turn, authority, caller_mode = _fallback_caller_identity(
        from_session=from_session,
        external_agent=external_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
    )
    eff_perm = stricter_mode(caller_mode, permission_mode) if (caller_mode and permission_mode) else permission_mode
    if authority.get("authority_tier") != "owner" and eff_perm in ("auto", "bypass"):
        raise ValueError(f"[manage_session error] non-owner peer caller cannot set permission_mode={eff_perm!r}")

    out = _manage_session_impl(
        action=action,
        session_id=sid,
        title=title,
        harness=harness,
        model=model,
        working_dir=working_dir,
        agent_id=agent_id,
        permission_mode=eff_perm or "",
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
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    ident = _normalize_session_ref(session)
    bus_mod = _load_bus()
    if bus_mod is not None and hasattr(bus_mod, "bus_control"):
        caller = _resolve_bus_caller(
            bus_mod, bus_token=bus_token, from_session=from_session,
            external_agent=external_agent, external_thread_id=external_thread_id,
            cwd=cwd, local=local,
        )
        return _check_bus_error(_invoke_bus(
            bus_mod.bus_control,
            caller,
            action="stop",
            target=ident,
            archive=bool(archive),
            stop_only=not bool(archive),
            reason=reason,
        ))

    from openprogram.programs.tools.agents.send_message.close_agent.close_agent import (
        _close_agent_impl,
    )

    out = _close_agent_impl(target=ident, reason=reason, stop_only=not bool(archive))
    if out.startswith("[close_agent error]") or out.startswith("[close_agent refused]"):
        raise ValueError(out)
    return out


def _normalize_room_tool_kwargs(tool_name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    out = dict(kwargs)
    if tool_name == "room_manage":
        raw_action = str(out.get("action") or "").strip().lower()
        out["action"] = {"inspect": "status", "detach": "remove"}.get(raw_action, raw_action)
        if not out.get("name") and out.get("title"):
            out["name"] = out.pop("title")
        if not out.get("session_id") and out.get("session"):
            out["session_id"] = _normalize_session_ref(str(out.pop("session")))
        if not out.get("brief") and out.get("prompt"):
            out["brief"] = out.pop("prompt")
    elif tool_name == "board_post":
        if not out.get("text") and out.get("message"):
            out["text"] = out.pop("message")
        out.pop("channel", None)
    elif tool_name == "board_read":
        out.pop("channel", None)
    elif tool_name == "work_item":
        if not out.get("owner_role") and out.get("assignee"):
            out["owner_role"] = out.pop("assignee")
        if not out.get("result") and out.get("note"):
            out["result"] = out.pop("note")
    return out


def _dispatch_room_tool(
    tool_name: str,
    *,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
    **kwargs: Any,
) -> str:
    """Delegate Room/Board/Work MCP tools to ``peer_agents.rooms`` or ``peer_agents.bus`` when loaded."""
    rooms_mod = _load_peer_submodule("rooms")
    if rooms_mod is not None:
        ensure = getattr(rooms_mod, "ensure_resolver_registered", None)
        if callable(ensure):
            ensure()
    handler = getattr(rooms_mod, tool_name, None) if rooms_mod is not None else None
    bus_mod = _load_bus()
    if handler is None and bus_mod is not None:
        handler = getattr(bus_mod, tool_name, None)
    if handler is None:
        raise LookupError("Rooms service not yet registered")
    norm_kwargs = _normalize_room_tool_kwargs(tool_name, kwargs)
    try:
        if bus_mod is not None and hasattr(bus_mod, "resolve_caller"):
            caller = _resolve_bus_caller(
                bus_mod, bus_token=bus_token, from_session=from_session,
                external_agent=external_agent, external_thread_id=external_thread_id,
                cwd=cwd, local=local,
            )
            return _check_bus_error(_invoke_bus(handler, caller, **norm_kwargs))
        return _check_bus_error(_format_bus_output(handler(**norm_kwargs)))
    except (KeyError, PermissionError) as exc:
        msg = exc.args[0] if (isinstance(exc, KeyError) and exc.args) else exc
        raise ValueError(str(msg) or type(exc).__name__) from None


def _room_manage(**kwargs: Any) -> str:
    return _dispatch_room_tool("room_manage", **kwargs)


def _board_post(**kwargs: Any) -> str:
    return _dispatch_room_tool("board_post", **kwargs)


def _board_read(**kwargs: Any) -> str:
    return _dispatch_room_tool("board_read", **kwargs)


def _work_item(**kwargs: Any) -> str:
    return _dispatch_room_tool("work_item", **kwargs)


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
        session_read=_session_read,
        session_send=_session_send,
        session_create=_session_create,
        session_manage=_session_manage,
        session_stop=_session_stop,
        room_manage=_room_manage,
        board_post=_board_post,
        board_read=_board_read,
        work_item=_work_item,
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


def _list_bus_mcp_payload() -> dict[str, Any]:
    from openprogram.models.gateway.address import worker_base_url
    from openprogram.models.gateway.agents import bus_wiring

    base = worker_base_url(stable=True)
    return {
        "base_url": base,
        "server": bus_wiring.SERVER_NAME,
        "targets": bus_wiring.list_bus_mcp_targets(base),
    }


def _put_bus_mcp_payload(agent_id: str, body: Any) -> tuple[int, dict[str, Any]]:
    from openprogram.models.gateway.address import worker_base_url
    from openprogram.models.gateway.agents import bus_wiring
    from openprogram.models.gateway.edit import ConfigUnreadable

    try:
        target_id = bus_wiring.normalize_target_id(agent_id)
    except ValueError as exc:
        return 404, {"error": str(exc)}
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return 400, {"error": "body must contain a boolean 'enabled' field"}
    base = str(body.get("base_url") or "").strip() or worker_base_url(stable=True)
    try:
        if body["enabled"]:
            row = bus_wiring.install_bus_mcp(target_id, base)
        else:
            row = bus_wiring.uninstall_bus_mcp(target_id, base_url=base)
    except ConfigUnreadable as exc:
        return 409, {"error": str(exc)}
    return 200, row


def register(app) -> None:
    register_ports()

    @app.get("/api/harnesses/bus-mcp")
    async def harness_bus_mcp_list(request: Request):
        """List standalone ``openprogram-sessions`` MCP status across external agents."""
        import asyncio

        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:read")
        if auth_err is not None:
            return auth_err
        return await asyncio.to_thread(_list_bus_mcp_payload)

    @app.put("/api/harnesses/{agent_id}/bus-mcp")
    async def harness_bus_mcp_put(agent_id: str, request: Request):
        """Enable or disable standalone ``openprogram-sessions`` MCP in ``agent_id``'s config."""
        import asyncio

        from fastapi.responses import JSONResponse

        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        try:
            body = await request.json()
        except ValueError:
            body = None
        status, payload = await asyncio.to_thread(_put_bus_mcp_payload, agent_id, body)
        return JSONResponse(payload, status_code=status)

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
