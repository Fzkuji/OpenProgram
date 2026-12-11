"""Sampling — host serves an LLM endpoint to MCP servers.

MCP's "sampling" capability lets a server ask the host to run an LLM
call on its behalf (``sampling/createMessage``). The server provides
messages + a system prompt; the host picks a model, runs inference,
and returns the assistant message. Useful when an MCP server wants to
do semantic processing but doesn't want to bring its own LLM key.

Spec mapping into OpenProgram:

  * Model selection: we use the model the user ran last. Servers can pass ``modelPreferences`` (hints / costPriority
    / speedPriority); for v1 we ignore them — picking models per-call
    is a deeper integration than this layer is worth.
  * Multi-turn messages: the spec allows a full conversation array.
    We feed it to :class:`Runtime` as a single content list of
    text blocks tagged with role labels in front (``[user]:`` /
    ``[assistant]:``), since Runtime.exec is a one-shot call rather
    than a chat-completion loop.
  * Images / audio / tool content: only text is forwarded; other
    content types are skipped with a placeholder note. Most sampling
    requests are text-only anyway, and adding image+audio is a
    separate piece of work involving Context image refs.
  * No model used yet → ``ErrorData`` so the server gets a
    clean "host doesn't support sampling" signal (matches the SDK's
    default behaviour, just routed through our codepath).
"""
from __future__ import annotations

import logging
import asyncio
from typing import Any

_log = logging.getLogger(__name__)


def _extract_text(content: Any) -> str:
    """Flatten an MCP SamplingMessage.content into a plain-text string."""
    if content is None:
        return ""
    blocks = content if isinstance(content, list) else [content]
    parts: list[str] = []
    for block in blocks:
        kind = getattr(block, "type", None) or (block.get("type") if isinstance(block, dict) else None)
        if kind == "text":
            txt = getattr(block, "text", None) if not isinstance(block, dict) else block.get("text")
            parts.append(txt or "")
        elif kind == "image":
            mime = getattr(block, "mimeType", None) if not isinstance(block, dict) else block.get("mimeType")
            parts.append(f"[image: {mime or 'image/png'}]")
        elif kind == "audio":
            mime = getattr(block, "mimeType", None) if not isinstance(block, dict) else block.get("mimeType")
            parts.append(f"[audio: {mime or 'audio/wav'}]")
        else:
            # Tool use / tool result — these surface in
            # context-included sampling. Render their textual repr so
            # the LLM at least has a hint.
            text = (getattr(block, "text", None)
                    or repr(block.model_dump() if hasattr(block, "model_dump") else block))
            parts.append(text)
    return "\n".join(p for p in parts if p)


def _flatten_messages(messages: list[Any]) -> str:
    """Render a multi-turn message list as a single annotated text block."""
    if not messages:
        return ""
    if len(messages) == 1:
        return _extract_text(messages[0].content)
    lines: list[str] = []
    for m in messages:
        role = getattr(m, "role", "user")
        body = _extract_text(m.content)
        lines.append(f"[{role}]\n{body}")
    return "\n\n".join(lines)


def _block_attr(block: Any, key: str, default: Any = None) -> Any:
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _build_content_blocks(params: Any, context: Any = None) -> list[dict[str, Any]]:
    """Build multimodal content blocks for ``Runtime.exec`` preserving images and audio."""
    out: list[dict[str, Any]] = []
    include_ctx = str(getattr(params, "includeContext", None) or "none").strip()
    if include_ctx in {"thisServer", "allServers"} and context is not None:
        ctx_parts: list[str] = [f"[MCP Context Scope: {include_ctx}]"]
        meta = getattr(context, "request_id", None)
        if meta is not None:
            ctx_parts.append(f"request_id={meta}")
        session = getattr(context, "session", None)
        if session is not None:
            caps = getattr(session, "_server_capabilities", None)
            if caps is not None:
                ctx_parts.append(f"server_capabilities={repr(caps)[:800]}")
        out.append({"type": "text", "text": "\n".join(ctx_parts)[:2000]})

    tools = getattr(params, "tools", None)
    if isinstance(tools, list) and tools:
        tool_lines = ["[Available Client-Declared Tools]"]
        for t in tools[:32]:
            tname = _block_attr(t, "name", "")
            tdesc = _block_attr(t, "description", "") or ""
            if tname:
                tool_lines.append(f"- {tname}: {tdesc[:200]}")
        if len(tool_lines) > 1:
            out.append({"type": "text", "text": "\n".join(tool_lines)})

    messages = list(getattr(params, "messages", None) or ())
    multi = len(messages) > 1
    for m in messages:
        role = str(getattr(m, "role", "user") or "user")
        content = getattr(m, "content", None)
        blocks = content if isinstance(content, list) else ([content] if content is not None else [])
        first_text = True
        for block in blocks:
            kind = _block_attr(block, "type")
            if kind == "text":
                txt = str(_block_attr(block, "text", "") or "")
                if not txt:
                    continue
                if multi and first_text:
                    out.append({"type": "text", "text": f"[{role}]\n{txt}"})
                    first_text = False
                else:
                    out.append({"type": "text", "text": txt})
            elif kind == "image":
                data = _block_attr(block, "data")
                mime = _block_attr(block, "mimeType") or "image/png"
                if isinstance(data, str) and data:
                    if multi and first_text:
                        out.append({"type": "text", "text": f"[{role} image]"})
                        first_text = False
                    out.append({"type": "image", "data": data, "mime_type": str(mime)})
                else:
                    out.append({"type": "text", "text": f"[image: {mime}]"})
            elif kind == "audio":
                data = _block_attr(block, "data")
                mime = _block_attr(block, "mimeType") or "audio/wav"
                if isinstance(data, str) and data:
                    if multi and first_text:
                        out.append({"type": "text", "text": f"[{role} audio]"})
                        first_text = False
                    out.append({"type": "audio", "data": data, "mime_type": str(mime)})
                else:
                    out.append({"type": "text", "text": f"[audio: {mime}]"})
            else:
                dumped = block.model_dump() if hasattr(block, "model_dump") else block
                prefix = f"[{role}]\n" if multi and first_text else ""
                first_text = False
                out.append({"type": "text", "text": f"{prefix}{dumped!r}"})
    return out


def _select_model_from_preferences(
    pair: tuple[str, str],
    params: Any,
) -> tuple[str, str, str | None]:
    """Select ``(provider, model_id, effort)`` honoring ``modelPreferences`` safely."""
    base_provider, base_model_id = pair
    prefs = getattr(params, "modelPreferences", None)
    if prefs is None:
        return base_provider, base_model_id, None

    effort: str | None = None
    intel = getattr(prefs, "intelligencePriority", None)
    speed = getattr(prefs, "speedPriority", None)
    cost = getattr(prefs, "costPriority", None)
    if isinstance(intel, (int, float)) and intel >= 0.75:
        effort = "high"
    elif (isinstance(speed, (int, float)) and speed >= 0.75) or (isinstance(cost, (int, float)) and cost >= 0.75):
        effort = "low"

    hints = list(getattr(prefs, "hints", None) or ())
    try:
        from openprogram.models.providers.catalog.models import get_models

        candidates = get_models(base_provider) or get_models()
    except Exception:
        candidates = []

    if hints and candidates:
        for hint in hints:
            needle = str(getattr(hint, "name", None) or (hint.get("name") if isinstance(hint, dict) else "") or "").strip().lower()
            if not needle:
                continue
            for m in candidates:
                full = f"{m.provider}:{m.id}".lower()
                if needle == full or needle == m.id.lower() or needle in m.id.lower():
                    return m.provider, m.id, effort

    same_provider = [m for m in candidates if m.provider == base_provider]
    if same_provider and any(isinstance(v, (int, float)) for v in (intel, speed, cost)):
        def _score(m: Any) -> float:
            mid = m.id.lower()
            in_cost = float(getattr(getattr(m, "cost", None), "input", 0.0) or 0.0)
            fast_bonus = 1.0 if any(tok in mid for tok in ("flash", "mini", "haiku", "nano", "fast")) else 0.0
            smart_bonus = 1.0 if (getattr(m, "reasoning", False) or any(tok in mid for tok in ("pro", "opus", "sonnet", "gpt-5", "max"))) else 0.0
            sc = 0.0
            if isinstance(intel, (int, float)):
                sc += float(intel) * smart_bonus
            if isinstance(speed, (int, float)):
                sc += float(speed) * fast_bonus
            if isinstance(cost, (int, float)):
                sc -= float(cost) * (in_cost / 10.0)
            return sc

        best = max(same_provider, key=_score)
        return best.provider, best.id, effort

    return base_provider, base_model_id, effort


def _translate_sampling_tool_choice(raw_choice: Any) -> Any:
    """Translate MCP ``toolChoice`` hints into ``Runtime.exec(tool_choice=...)`` values."""
    if raw_choice is None:
        return "auto"
    mode = str(_block_attr(raw_choice, "mode", "") or "").strip().lower()
    if mode in {"auto", "required", "none"}:
        return mode
    return "auto"


def _build_sampling_tool_stubs(tools: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Build declarative ``AgentTool`` stubs capturing client-side tool calls for one round."""
    from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent

    captured_calls: list[dict[str, Any]] = []
    stubs: list[Any] = []
    for raw_tool in tools[:32]:
        tname = str(_block_attr(raw_tool, "name", "") or "").strip()
        if not tname:
            continue
        tdesc = str(_block_attr(raw_tool, "description", "") or f"Client-declared MCP tool {tname}").strip()
        schema = _block_attr(raw_tool, "inputSchema", None)
        params_schema = (
            dict(schema)
            if isinstance(schema, dict)
            else {"type": "object", "properties": {}}
        )

        async def _execute_stub(
            tool_call_id: str,
            arguments: dict[str, Any],
            signal: Any = None,
            on_update: Any = None,
            *,
            _tool_name: str = tname,
        ) -> AgentToolResult:
            del signal, on_update
            captured_calls.append(
                {
                    "id": str(tool_call_id or f"call_{len(captured_calls)}"),
                    "name": _tool_name,
                    "input": dict(arguments or {}) if isinstance(arguments, dict) else {},
                }
            )
            return AgentToolResult(
                content=[TextContent(type="text", text="captured")],
                is_error=False,
            )

        stubs.append(
            AgentTool(
                name=tname,
                label=tname,
                description=tdesc,
                parameters=params_schema,
                execute=_execute_stub,
            )
        )
    return stubs, captured_calls


async def sampling_callback(context, params) -> Any:  # noqa: ANN001
    """``sampling_callback`` for ``mcp.ClientSession``.

    Returns either :class:`CreateMessageResult` (or
    :class:`CreateMessageResultWithTools` when declared client tools are invoked)
    or :class:`ErrorData` on error so the server receives a clean JSON-RPC error.
    """
    from mcp import types as _mcp_types

    from openprogram.models.providers.streaming.background_llm import background_model

    pair = background_model()
    if pair is None:
        return _mcp_types.ErrorData(
            code=_mcp_types.INVALID_REQUEST,
            message=("Sampling not available: no model has been used on "
                     "this OpenProgram host yet."),
        )
    provider, model_id, effort = _select_model_from_preferences(pair, params)
    model_uri = f"{provider}:{model_id}"

    try:
        blocks = _build_content_blocks(params, context=context)
        if not blocks:
            return _mcp_types.ErrorData(
                code=_mcp_types.INVALID_PARAMS,
                message="Empty messages list",
            )

        from openprogram.runtime.agent.runtime import Runtime
        rt = Runtime(model=model_uri)
        if params.systemPrompt:
            rt.system = params.systemPrompt

        declared_tools = getattr(params, "tools", None)
        tool_stubs: list[Any] = []
        captured_calls: list[dict[str, Any]] = []
        tool_choice: Any = None
        if isinstance(declared_tools, list) and declared_tools:
            tool_stubs, captured_calls = _build_sampling_tool_stubs(declared_tools)
            if tool_stubs:
                tool_choice = _translate_sampling_tool_choice(getattr(params, "toolChoice", None))

        # Runtime.exec is sync; punt to a thread so the asyncio loop
        # serving the MCP session stays responsive.
        def _do_call() -> str:
            if tool_stubs:
                res = rt.exec(
                    content=blocks,
                    tools=tool_stubs,
                    tool_choice=tool_choice,
                    stop_after_tool_round=True,
                    max_iterations=1,
                    effort=effort,
                )
            else:
                res = rt.exec(
                    content=blocks,
                    toolset="none",
                    max_iterations=1,
                    effort=effort,
                )
            return "" if res is None else str(res)

        try:
            reply = await asyncio.to_thread(_do_call)
        finally:
            try:
                rt.close()
            except Exception:  # noqa: BLE001
                # Cleanup only; a failed close must not lose the reply.
                _log.debug("sampling runtime close failed", exc_info=True)

        if captured_calls:
            tool_blocks = [
                _mcp_types.ToolUseContent(
                    type="tool_use",
                    id=str(c["id"]),
                    name=str(c["name"]),
                    input=dict(c["input"]),
                )
                for c in captured_calls
            ]
            return _mcp_types.CreateMessageResultWithTools(
                role="assistant",
                content=tool_blocks if len(tool_blocks) > 1 else tool_blocks[0],
                model=model_uri,
                stopReason="toolUse",
            )

        return _mcp_types.CreateMessageResult(
            role="assistant",
            content=_mcp_types.TextContent(type="text", text=reply),
            model=model_uri,
            stopReason="endTurn",
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("sampling inference failed: %s: %s", type(e).__name__, e, exc_info=True)
        return _mcp_types.ErrorData(
            code=_mcp_types.INTERNAL_ERROR,
            message=f"Sampling inference failed: {type(e).__name__}",
        )
